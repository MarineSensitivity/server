"""custom titiler factory serving sql-driven cell tiles from a fixed cell-id cog."""
from __future__ import annotations

import base64
import binascii
import logging
import math
import os
import threading
import warnings
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional
from urllib.parse import urlencode

import duckdb
import numpy as np
import sqlglot
import sqlglot.expressions as exp
from fastapi import APIRouter, HTTPException, Query, Request
import rasterio
import rio_tiler
from rasterio.warp import transform_bounds
from rio_tiler.colormap import apply_cmap
from rio_tiler.colormap import cmap as default_cmap
from rio_tiler.errors import NoOverviewWarning, TileOutsideBounds
from rio_tiler.io import Reader
from rio_tiler.utils import render as utils_render
from starlette.responses import Response

# we intentionally ship the cell-id COG without overviews (nearest-resampled
# integer cell ids can't be averaged into pyramids without corruption), so the
# perf warning is noise
warnings.filterwarnings("ignore", category=NoOverviewWarning)

log = logging.getLogger("msens.factory")

COG_PATH    = os.environ.get("MSENS_CELLID_COG", "/share/data/derived/r_bio-oracle_planarea.tif")
DUCKDB_PATH = os.environ.get("MSENS_DUCKDB",    "/share/data/big/latest/sdm.duckdb")
MAX_ROWS    = int(os.environ.get("MSENS_MAX_ROWS", "1000000"))
LRU_SIZE    = int(os.environ.get("MSENS_LRU_SIZE", "128"))
# base URL of the Hive-partitioned serving surface (serve/model_cell/mdl_id=*/data_0.parquet).
# the `mdl_id` fast-path reads ONE partition by its exact path (anonymous GET, no listing) — the
# merged-model equivalent of the old sorted-single-file row-group prune. the default is the storage
# host (a Cloudflare Worker over R2); the AWS bucket this pointed at is retired (2026-12).
SERVE_MODEL_CELL = os.environ.get(
  "MSENS_SERVE_MODEL_CELL",
  "https://storage.oceanmetrics.io/marine-atlas/v8/serve/model_cell")

# disallowed statement / expression types
_FORBIDDEN_STATEMENTS = (
  exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Alter, exp.Create,
  exp.Command,  # catches ATTACH, PRAGMA, COPY, SET, CALL, LOAD, INSTALL, ...
  exp.Transaction, exp.Commit, exp.Rollback,
)
_FORBIDDEN_FN_PREFIXES = ("read_", "write_", "httpfs", "load_", "install_")


class SqlValidationError(ValueError):
  """raised when user-supplied SQL fails validation."""


def _json_safe(v):
  """replace inf / -inf / nan with descriptive strings so fastapi can serialize."""
  if isinstance(v, float):
    if math.isnan(v): return "NaN"
    if math.isinf(v): return "Infinity" if v > 0 else "-Infinity"
  return v


# ---- sql handling -----------------------------------------------------------

def _decode_sql(b64: str) -> str:
  pad = "=" * ((4 - len(b64) % 4) % 4)
  try:
    raw = base64.urlsafe_b64decode(b64 + pad)
    return raw.decode("utf-8")
  except (binascii.Error, UnicodeDecodeError) as e:
    raise SqlValidationError(f"bad base64url encoding: {e}") from e


def _validate_sql(sql: str) -> str:
  """parse + restrict; return canonical duckdb-dialect sql."""
  try:
    parsed = sqlglot.parse(sql, dialect="duckdb")
  except sqlglot.errors.ParseError as e:
    raise SqlValidationError(f"parse error: {e}") from e

  if len(parsed) != 1 or parsed[0] is None:
    raise SqlValidationError("must be exactly one statement")

  stmt = parsed[0]
  if not isinstance(stmt, exp.Select):
    raise SqlValidationError(f"must be SELECT, got {type(stmt).__name__}")

  for node in stmt.walk():
    if isinstance(node, _FORBIDDEN_STATEMENTS):
      raise SqlValidationError(f"forbidden statement: {type(node).__name__}")
    if isinstance(node, exp.Anonymous):
      name = (node.name or "").lower()
      if any(name.startswith(p) for p in _FORBIDDEN_FN_PREFIXES):
        raise SqlValidationError(f"forbidden function: {name}")

  return stmt.sql(dialect="duckdb")


def _decode_and_validate(sql_b64: str) -> str:
  try:
    return _validate_sql(_decode_sql(sql_b64))
  except SqlValidationError as e:
    raise HTTPException(status_code=400, detail=f"invalid sql: {e}") from e


# ---- duckdb -----------------------------------------------------------------

# one read-only connection per thread; lru cache on query results
_tls = threading.local()


def _get_conn() -> duckdb.DuckDBPyConnection:
  if not hasattr(_tls, "conn"):
    conn = duckdb.connect(DUCKDB_PATH, read_only=True)
    # httpfs so the mdl_key fast-path can read one serve partition over anonymous HTTPS
    try:
      conn.execute("INSTALL httpfs; LOAD httpfs;")
    except Exception:  # noqa: BLE001
      log.warning("httpfs load failed; mdl_key S3 fast-path unavailable", exc_info=True)
    _tls.conn = conn
  return _tls.conn


# The PUBLIC identifier is the stable `mdl_key` (e.g. "ms_merge|WORMS:137092"). The serving
# surface is partitioned by an INTERNAL integer `mdl_id` (compact, dense over sorted mdl_key) that
# can shift between releases — so it must NEVER appear in a client/app URL. We resolve mdl_key ->
# mdl_id here from the `model` registry (loaded once per release, keyed on the mtime cache-bust tag),
# so a bookmarked ?mdl_key= URL always points at the same model regardless of id renumbering.
@lru_cache(maxsize=8)
def _mdl_id_map(mtime: str) -> dict:  # noqa: ARG001  (mtime only keys the cache to the release)
  rows = _get_conn().execute("SELECT mdl_key, mdl_id FROM model").fetchall()
  return {str(k): int(v) for k, v in rows}


def _mdl_key_value_sql(mdl_key: str, mtime: Optional[str]) -> str:
  """server-built (trusted) query reading exactly one serve partition by exact path.

  Resolves the stable public `mdl_key` -> internal `mdl_id`, then reads that one partition
  (anonymous GET, no S3 LIST). Bypasses the client-SQL validator (which forbids read_parquet)
  because the path is fully server-controlled and `mdl_id` is an integer from the registry.
  """
  mid = _mdl_id_map(mtime or "").get(mdl_key)
  if mid is None:
    raise HTTPException(status_code=404, detail=f"unknown mdl_key: {mdl_key}")
  return (
    "SELECT cell_id, CAST(val AS DOUBLE) AS value "
    f"FROM read_parquet('{SERVE_MODEL_CELL}/mdl_id={int(mid)}/data_0.parquet')"
  )


def _resolve_canonical(sql: Optional[str], mdl_key: Optional[str], mtime: Optional[str]) -> str:
  """pick the merged-model fast-path (stable mdl_key) or a validated client sql."""
  if mdl_key:
    return _mdl_key_value_sql(mdl_key, mtime)
  if not sql:
    raise HTTPException(status_code=400, detail="provide either mdl_key or sql")
  return _decode_and_validate(sql)


@lru_cache(maxsize=LRU_SIZE)
def _load_value_map(canonical_sql: str) -> np.ndarray:
  """run validated sql; return dense np.float64 indexed by cell_id, NaN elsewhere."""
  wrapped = (
    "SELECT CAST(cell_id AS INTEGER) AS cell_id, "
    "CAST(value AS DOUBLE) AS value "
    f"FROM ({canonical_sql}) _msens_t "
    f"LIMIT {MAX_ROWS + 1}"
  )
  result = _get_conn().execute(wrapped).fetchnumpy()
  cell_ids = result["cell_id"]
  values   = result["value"]

  if len(cell_ids) > MAX_ROWS:
    raise HTTPException(status_code=400, detail=f"row cap {MAX_ROWS} exceeded")
  if len(cell_ids) == 0:
    raise HTTPException(status_code=404, detail="sql returned no rows")

  # strip nulls (numpy arrays from duckdb use NaN for null doubles, -MAXINT for null ints)
  valid = np.isfinite(values.astype(np.float64)) & (cell_ids > 0)
  cell_ids = cell_ids[valid].astype(np.int64)
  values   = values[valid].astype(np.float64)

  if len(cell_ids) == 0:
    raise HTTPException(status_code=404, detail="sql returned no positive cell_ids with finite values")

  max_id = int(cell_ids.max())
  vmap = np.full(max_id + 1, np.nan, dtype=np.float64)
  vmap[cell_ids] = values
  return vmap


# ---- cog metadata (cached once) ---------------------------------------------

@lru_cache(maxsize=1)
def _cog_geographic_bounds() -> tuple[float, float, float, float]:
  """EPSG:4326 bounding box of the cell-id COG."""
  with Reader(COG_PATH) as src:
    ds = src.dataset
    return tuple(transform_bounds(ds.crs, "EPSG:4326", *ds.bounds, densify_pts=21))


# ---- tile rendering ---------------------------------------------------------

def _parse_rescale(s: Optional[str]) -> Optional[tuple[float, float]]:
  if not s:
    return None
  parts = s.split(",")
  if len(parts) != 2:
    raise HTTPException(status_code=400, detail="rescale must be 'min,max'")
  try:
    return (float(parts[0]), float(parts[1]))
  except ValueError:
    raise HTTPException(status_code=400, detail="rescale values must be numeric")


def _get_colormap(name: str):
  try:
    return default_cmap.get(name)
  except (KeyError, Exception) as e:
    raise HTTPException(status_code=400, detail=f"unknown colormap '{name}': {e}") from e


def _parse_hex_color(s: str) -> tuple[int, int, int, int]:
  """accept '#rrggbb', 'rrggbb', '#rrggbbaa', or 'rrggbbaa'."""
  raw = s.lstrip("#").lower()
  try:
    if len(raw) == 6:
      return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16), 255)
    if len(raw) == 8:
      return (int(raw[0:2], 16), int(raw[2:4], 16),
              int(raw[4:6], 16), int(raw[6:8], 16))
  except ValueError:
    pass
  raise HTTPException(status_code=400,
                      detail=f"color must be #rrggbb or #rrggbbaa hex; got '{s}'")


def _empty_tile_png() -> bytes:
  # rio_tiler.utils.render(data=(bands,H,W), mask=(H,W)) appends mask as the
  # alpha channel → use 3-band rgb so output is a 4-band RGBA PNG.
  rgb  = np.zeros((3, 256, 256), dtype=np.uint8)
  mask = np.zeros((256, 256),    dtype=np.uint8)
  return utils_render(rgb, mask=mask, img_format="PNG")


def _render_mask_tile(
    z: int, x: int, y: int, vmap: np.ndarray, color: str) -> bytes:
  """single-color mask: every valid pixel in the tile rendered as `color`.

  Value magnitude is ignored — only cell_id presence/validity is used to
  decide visibility. Matches the old msens::add_cells(r_outside_pra, ...)
  pattern where the raster was a binary 1/NA mask rendered at uniform gray.
  """
  r_, g_, b_, a_ = _parse_hex_color(color)
  try:
    with Reader(COG_PATH) as src:
      img = src.tile(x, y, z, tilesize=256, resampling_method="nearest")
  except TileOutsideBounds:
    return _empty_tile_png()

  cellid   = img.data[0].astype(np.int64)
  cog_mask = img.mask

  flat = cellid.ravel()
  in_range = (flat > 0) & (flat < len(vmap))
  valid = np.zeros_like(flat, dtype=bool)
  valid[in_range] = np.isfinite(vmap[flat[in_range]])
  valid_2d = valid.reshape(cellid.shape)

  rgb = np.empty((3, 256, 256), dtype=np.uint8)
  rgb[0].fill(r_)
  rgb[1].fill(g_)
  rgb[2].fill(b_)

  # alpha = min(color_alpha, visible-pixel-alpha)
  final_mask = (((cog_mask > 0) & valid_2d).astype(np.uint16) * a_).astype(np.uint8)
  return utils_render(rgb, mask=final_mask, img_format="PNG")


def _render_tile(
    z: int, x: int, y: int, vmap: np.ndarray,
    colormap_name: str, rescale: tuple[float, float]) -> bytes:

  try:
    with Reader(COG_PATH) as src:
      img = src.tile(x, y, z, tilesize=256, resampling_method="nearest")
  except TileOutsideBounds:
    log.info("tile %d/%d/%d outside cog bounds → empty png", z, x, y)
    return _empty_tile_png()

  # img.data shape (bands, 256, 256); band 0 holds integer cell ids
  cellid   = img.data[0].astype(np.int64)
  cog_mask = img.mask  # 2D, uint8; 255 where valid

  flat = cellid.ravel()
  in_range = (flat > 0) & (flat < len(vmap))
  out = np.full(flat.shape, np.nan, dtype=np.float64)
  out[in_range] = vmap[flat[in_range]]
  values = out.reshape(cellid.shape)

  log.info(
    "tile %d/%d/%d: cellid[min=%d max=%d], cog_mask valid=%d, "
    "in_range=%d, vmap len=%d, values finite=%d",
    z, x, y,
    int(cellid.min()), int(cellid.max()),
    int((cog_mask > 0).sum()),
    int(in_range.sum()),
    len(vmap),
    int(np.isfinite(values).sum()))

  rmin, rmax = rescale
  if rmax <= rmin:
    rmax = rmin + 1.0
  scaled    = np.clip((values - rmin) / (rmax - rmin), 0.0, 1.0) * 255.0
  scaled_u8 = np.nan_to_num(scaled, nan=0).astype(np.uint8)

  # apply colormap explicitly: (1,H,W) uint8 → (4,H,W) RGBA uint8 + (H,W) alpha
  data_3d = scaled_u8[np.newaxis, ...]
  rgba, alpha_from_cmap = apply_cmap(data_3d, _get_colormap(colormap_name))

  # pass RGB only; mask kwarg becomes the alpha channel in render output
  rgb        = rgba[:3]
  valid_2d   = ((cog_mask > 0) & np.isfinite(values)).astype(np.uint8) * 255
  final_mask = np.bitwise_and(alpha_from_cmap, valid_2d)

  log.info(
    "tile %d/%d/%d: alpha_cmap nz=%d, valid_2d nz=%d, final_mask nz=%d",
    z, x, y,
    int((alpha_from_cmap > 0).sum()),
    int((valid_2d > 0).sum()),
    int((final_mask > 0).sum()))

  return utils_render(rgb, mask=final_mask, img_format="PNG")


# ---- factory ----------------------------------------------------------------

@dataclass
class MsensCellsFactory:
  """sql-driven cell tiles backed by a fixed cell-id COG."""
  router: APIRouter = field(default_factory=APIRouter)

  def __post_init__(self):
    self._register_routes()

  def _register_routes(self):
    router = self.router

    @router.get("/bounds")
    def bounds():
      """geographic (EPSG:4326) bounds of the cell-id cog."""
      return {"bounds": list(_cog_geographic_bounds()), "crs": "EPSG:4326"}

    @router.get("/debug/cog")
    def debug_cog():
      """inspect the underlying cell-id COG (nodata, zoom range, dtype, bounds)."""
      with Reader(COG_PATH) as src:
        ds = src.dataset
        out = {
          "path":           COG_PATH,
          "rio_tiler":      rio_tiler.__version__,
          "rasterio":       rasterio.__version__,
          "bounds_native":  [_json_safe(v) for v in ds.bounds],
          "transform":      [_json_safe(v) for v in ds.transform],
          "crs":            str(ds.crs),
          "crs_wkt":        ds.crs.to_wkt() if ds.crs else None,
          "width":          ds.width,
          "height":         ds.height,
          "count":          ds.count,
          "dtypes":         [str(dt) for dt in ds.dtypes],
          "nodata_values":  [_json_safe(v) for v in ds.nodatavals],
          "overviews":      ds.overviews(1) if ds.count >= 1 else [],
        }
        try:
          bb = transform_bounds(ds.crs, "EPSG:4326", *ds.bounds, densify_pts=21)
          out["bounds_geographic"] = [_json_safe(v) for v in bb]
        except Exception as e:
          out["bounds_geographic_err"] = repr(e)
        try:
          out["minzoom"] = src.minzoom
          out["maxzoom"] = src.maxzoom
        except Exception as e:
          out["zoom_err"] = repr(e)
        return out

    @router.get("/debug/tile/{z}/{x}/{y}")
    def debug_tile(z: int, x: int, y: int):
      """read a tile and report what rio-tiler actually returns."""
      try:
        with Reader(COG_PATH) as src:
          img = src.tile(x, y, z, tilesize=256, resampling_method="nearest")
      except TileOutsideBounds:
        return {"status": "outside_bounds"}
      cellid = img.data[0].astype(np.int64)
      m      = img.mask
      uniq, counts = np.unique(cellid, return_counts=True)
      top = sorted(zip(uniq.tolist(), counts.tolist()), key=lambda kv: -kv[1])[:10]
      return {
        "status":         "ok",
        "dtype":          str(img.data.dtype),
        "data_shape":     list(img.data.shape),
        "mask_valid_px":  int((m > 0).sum()),
        "mask_total_px":  int(m.size),
        "cellid_min":     int(cellid.min()),
        "cellid_max":     int(cellid.max()),
        "cellid_zero_px": int((cellid == 0).sum()),
        "cellid_neg_px":  int((cellid < 0).sum()),
        "top10_cellid_by_count": top,
        "bounds":         list(img.bounds),
        "crs":            str(img.crs),
      }

    @router.get("/statistics")
    def statistics(
        sql:     Optional[str] = Query(None, description="base64url-encoded SELECT cell_id, value ..."),
        mdl_key: Optional[str] = Query(None, description="stable model key fast-path (one serve partition)"),
        mtime:   Optional[str] = Query(None, description="optional cache-bust tag — DuckDB mtime")):
      """min/max/percentiles of the result — used by clients to set rescale."""
      canonical = _resolve_canonical(sql, mdl_key, mtime)
      vmap = _load_value_map(canonical)
      vals = vmap[np.isfinite(vmap)]
      return {
        "n":    int(len(vals)),
        "min":  float(vals.min()),
        "max":  float(vals.max()),
        "mean": float(vals.mean()),
        "std":  float(vals.std()),
        "p2":   float(np.percentile(vals,  2)),
        "p50":  float(np.percentile(vals, 50)),
        "p98":  float(np.percentile(vals, 98)),
      }

    @router.get("/tilejson.json")
    def tilejson(
        request: Request,
        sql:      Optional[str] = Query(None, description="base64url-encoded SELECT cell_id, value ..."),
        mdl_key:  Optional[str] = Query(None, description="stable model key fast-path (one serve partition)"),
        colormap: str = Query("spectral_r"),
        rescale:  Optional[str] = Query(None, description="'min,max'"),
        mtime:    Optional[str] = Query(None, description="optional cache-bust tag — DuckDB mtime"),
        minzoom:  int = Query(0),
        maxzoom:  int = Query(12)):
      """tilejson document pointing at the /tiles endpoint."""
      # validate early
      _resolve_canonical(sql, mdl_key, mtime)
      bb = list(_cog_geographic_bounds())

      params = {"colormap": colormap}
      if mdl_key: params["mdl_key"] = mdl_key
      elif sql:   params["sql"]     = sql
      if rescale: params["rescale"] = rescale
      if mtime:   params["mtime"]   = mtime
      # `color` is not in the tilejson arg list (add it manually if the
      # caller composes single-color mask URLs directly via cell_tile_url)
      qs = urlencode(params)
      base = str(request.base_url).rstrip("/")
      return {
        "tilejson": "2.2.0",
        "name":     "msens-cells",
        "bounds":   bb,
        "center":   [(bb[0]+bb[2])/2, (bb[1]+bb[3])/2, minzoom],
        "minzoom":  minzoom,
        "maxzoom":  maxzoom,
        "tiles":    [f"{base}/msens/tiles/{{z}}/{{x}}/{{y}}.png?{qs}"],
      }

    @router.get("/tiles/{z}/{x}/{y}.png", response_class=Response)
    def tile(
        z: int, x: int, y: int,
        sql:      Optional[str] = Query(None),
        mdl_key:  Optional[str] = Query(None, description="stable model key fast-path (one serve partition)"),
        colormap: str = Query("spectral_r"),
        rescale:  Optional[str] = Query(None),
        color:    Optional[str] = Query(
          None,
          description="hex #rrggbb[aa]; if set, render all valid pixels in this color "
                      "(single-color mask) and ignore colormap/rescale"),
        mtime:    Optional[str] = Query(None)):
      canonical = _resolve_canonical(sql, mdl_key, mtime)
      vmap = _load_value_map(canonical)

      if color is not None:
        png = _render_mask_tile(z, x, y, vmap, color)
      else:
        r = _parse_rescale(rescale)
        if r is None:
          finite = vmap[np.isfinite(vmap)]
          if len(finite) == 0:
            raise HTTPException(status_code=404, detail="empty value map")
          r = (float(finite.min()), float(finite.max()))
        png = _render_tile(z, x, y, vmap, colormap, r)

      return Response(
        png,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"})
