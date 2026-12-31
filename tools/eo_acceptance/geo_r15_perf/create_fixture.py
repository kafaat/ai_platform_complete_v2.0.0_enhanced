from pathlib import Path
import os
import numpy as np
import cog_writer, object_store
from rasterio.transform import from_origin
from tools.eo_acceptance.qualify_raster_zarr import _materialize
root=Path(os.environ["RUNNER_TEMP"])/"geo-r15-perf-fixture"
root.mkdir()
assert not object_store.enabled()
rng=np.random.default_rng(142301)
values=rng.uniform(-1,1,(1024,1024)).astype("float32")
values[::11,2::7]=np.nan
values[:48,:48]=np.nan
src=root/"source.tif"
r=cog_writer.write_cog(values,str(src),from_origin(400000,1600000,10,10),crs="EPSG:32638",band_unit="unitless")
assert r["written"] and r["validation"]["valid"]
out=root/"bundle"
out.mkdir()
digest, manifest, _ = _materialize(src.as_uri(),out,object_store,identity={"indicator":"ndvi"},expected_valid_ratio=None)
(root/"manifest.sha256").write_text(digest+"\n")
