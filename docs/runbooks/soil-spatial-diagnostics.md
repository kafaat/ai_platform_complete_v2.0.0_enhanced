# Soil sampling and residual screening

Run from the repository root with the soil service Python environment. Group observations by field, campaign, depth, measurement method, property and unit before analysis. All sites and candidate targets must use the same WGS84 UTM zone in metres. Verify that every candidate is accessible and inside the surveyed boundary. The tool has no boundary or land-access data.

```sh
python services/soil-service/soil_spatial_diagnostics.py --schema
python services/soil-service/soil_spatial_diagnostics.py <<'SURVEY'
{
  "field_id":"synthetic-01", "campaign_id":"demo-01",
  "property_name":"ec_ds_m", "unit":"dS/m", "depth_cm":20,
  "epsg":32638, "radius_m":200, "budget":1,
  "samples":[
    {"x_m":500000,"y_m":1700000,"value":1},
    {"x_m":500100,"y_m":1700000,"value":3},
    {"x_m":500000,"y_m":1700100,"value":3},
    {"x_m":500100,"y_m":1700100,"value":1}
  ],
  "targets":[
    {"x_m":500050,"y_m":1700050},
    {"x_m":500200,"y_m":1700050}
  ]
}
SURVEY
```

The centre estimate is 2 dS/m with weighted neighbour standard deviation 1 dS/m. The second target falls outside the local sample hull. Its estimate stays null and the sampling plan selects it to fill a gap. This assumes its eligibility was checked upstream.

The four corners have no support when held out, so the residual test is unavailable. For richer surveys, inspect eligible_n versus total_n before interpreting MAE or Moran’s I. Record the radius, seed and coverage. The exploratory permutation result is sensitive to the spatial weights and shared training sites. It cannot certify a model, establish a causal mechanism or determine treatment. Weighted dispersion is descriptive and has no confidence level.
