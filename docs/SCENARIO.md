# 近岸服务船的轴承报警谱段和转速区间的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`search-bearing-alarms` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-bearing-index` | `edition`、`accepted` |
| 2 | `publish-bearing-index` | `edition`、`epoch` |
| 3 | `bind-vibration-exporter` | `generation` |
| 4 | `ingest-bearing-bands` | `recorded` |
| 5 | `bind-vibration-exporter` | `generation` |
| 6 | `ingest-bearing-bands` | `recorded` |
| 7 | `search-bearing-alarms` | `selected`、`epoch` |
| 8 | `record-bearing-review` | `recorded`、`item` |
| 9 | `ingest-bearing-bands` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `search-bearing-alarms` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `ingest-bearing-bands` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `search-bearing-alarms` | `selected` |
| 16 | `stage-bearing-index` | `edition` |
| 17 | `publish-bearing-index` | HTTP 409 |
| 18 | `mirror-search-query` | `unsafe`、`lost` |
| 19 | `publish-bearing-index` | `edition`、`epoch` |
| 20 | `ingest-bearing-bands` | HTTP 409 |
| 21 | `sample-outcomes` | 业务成功 |
| 22 | `stage-bearing-index` | `edition` |
| 23 | `open-study-order` | `status`、`total_adopted` |
| 24 | `search-bearing-alarms` | `selected` |
| 25 | `read-study-order` | `total_adopted`、`total_traffic` |
| 26 | `mirror-search-query` | `unsafe`、`lost` |
| 27 | `issue-promotion-receipt` | `status`、`total`、`target_epoch` |
| 28 | `publish-bearing-index` | HTTP 409 |
| 29 | `activate-promotion` | `activated`、`epoch` |
| 30 | `read-promotion-receipt` | `status`、`activated_epoch` |
| 31 | `read-study-order` | `status`、`total_adopted` |

第 22–31 步演示独立观测研究单：开单圈定转速桶格并固定抽中比例、每格最低份数与总限额；查询按单抽样采用，同一有效帧只计一份；影子比对通过仍须研究单验收；换版回执写明研究单号、各格采用数和总数；生效期间凭研究单号回读放行明细。
| 22 | `stage-bearing-index` | `edition`、`accepted` |
| 23 | `open-study-order` | `status`、`budget` |
| 24 | `search-bearing-alarms` | `selected`（抽中入格采用一份） |
| 25 | `read-study-order` | `total_adopted`、`total_traffic` |
| 26 | `mirror-search-query` | `unsafe`、`lost` |
| 27 | `issue-promotion-receipt` | `status`、`total`、`target_epoch` |
| 28 | `publish-bearing-index` | HTTP 409（研究单挂起候选换版） |
| 29 | `activate-promotion` | `activated`、`epoch`、`handling` |
| 30 | `read-promotion-receipt` | `status`、`activated_epoch` |
| 31 | `read-study-order` | `status`、`total_adopted` |
