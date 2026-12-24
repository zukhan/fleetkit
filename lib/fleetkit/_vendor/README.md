# Vendored code

`tomli/` is tomli 1.0.3 (https://github.com/hukkin/tomli), MIT licensed; its licence is in
`tomli/LICENSE`. It is used only on Python 3.9 and 3.10, which have no `tomllib`.

The one change from upstream: its three internal imports are relative (`from ._parser import ...`),
so the copy works from inside this package. Use it through `fleetkit.config.loads`, never directly.
