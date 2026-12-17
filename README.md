# opendata.scot_pipeline

The weekly pipeline that harvests datasets for [Open Data Scotland](https://opendata.scot). Every Friday it runs scripts from [the_od_bods](https://github.com/OpenDataScotland/the_od_bods) repo to collect and clean data from Scottish open data portals, then commits the results to the [jkan](https://github.com/OpenDataScotland/jkan) site.

## Pipeline runtime

How long each run takes, updated automatically at the end of every run. The raw figures are in [`stats/runtime_history.csv`](stats/runtime_history.csv).

![Line chart of pipeline runtime in minutes for each run](stats/pipeline_runtime.svg)
