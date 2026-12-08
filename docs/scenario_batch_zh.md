# 100% MATSim：2035四情景 × 十个seed（v3）

本次交付程序及Python合成数据回归验证，不启动真实排放实验。下面的命令供手动运行。

## 默认范围与输入

入口为 `scripts/run_scenario_batch.py`。默认四情景 `2035_bau、2035_acc_adopt、2035_del_adopt、2035_pol_align`，每个seed 1–10，共 **40次独立离线排放运行**，串行执行。

默认输入：

- `data/MATSim/events/output_events_100.xml.gz`
- `data/MATSim/vehicles/output_allVehicles_with_events_100_ids.xml.gz`
- `data/MATSim/network/QC_network_fixed_1022.xml`
- FSA边界、agent–FSA lookup、2013–2020 SAAQ个人车辆历史、地区人口预测及历史BEV车身份额。

100%指上述交通events和vehicles；扩样系数为1，结果均为模拟日指标，不乘10或365。每个seed按新分配的车型独立生成排放事件，不复用旧情景emission events。交通路线和MATSim车辆总量保持原输入口径。

**默认不运行2020 REF，也不读取或要求 `fsa_vehicle_share_2020.parquet`。** 2013–2020历史仍用于未来预测。兼容显式 `--scenarios 2020_REF`，此时才需要2020历史车型比例，且只运行明确选择的情景。

新输出根目录为 `output/batch_100_2035_10seeds_v3/`，schema版本3。旧 `data/output/`、`output/batch_100_10seeds/` 等目录保留，不能直接混入新模型缓存。

## 最新预测口径

### 有效车型与车队校准

每个FSA均采用最新城市车队图的校准算法：历史有效车队数、有效新增数按车型模型统计，排除 `unknown、other、hev_van/pickup` 等未建模记录，以相同的六类车型范围估算车辆拥有率和新增率，再应用人口预测。

原始登记总数继续存入历史缓存，用于 `cache/history_scope_diagnostics.csv` 中的原始/有效数量差额诊断，不再用于未来车队校准。**这不删除任何MATSim非公交车辆**；包括EV、非EV及零里程车辆在内，仍逐辆分配类型。

沿用原有退出算法，不以新的存量曲线替换。验证2021–2040逐年车队总量与人口控制一致、退出非负且不超过原车队可用数量；无效FSA记录原因并采用同情景、同年份的城市车队规模加权平均。无法构建城市平均时停止。`UNKNOWN`也使用城市加权平均。

### BAU与采用情景

- BAU：保留第一阶段递推，固定2020年实际新增EV份额和上限K=1，等权拟合2021–2040全部第一阶段预测。
- 加速/延迟：2021–2024与BAU一致，以2024年BAU份额为起点，2035年目标分别为**拟合后BAU新增EV份额的1.20和0.80倍**。两点锚定，采用当前正式模型的渐变Gompertz速率衔接；可行时起始斜率与BAU一致，低目标按非负终点速率约束调整。2035后沿用终点速率。
- 政策情景：沿用现有年度政策目标。

这里的±20%针对**新增车辆EV份额的目标**，不是直接改变2035存量EV份额。通过车队存量演化，提取2035存量车型比例，再分配给MATSim车辆。

批处理审计模型标识、2020/2024/2035锚点、完整拟合年份、目标来源、倍率和实际中间年份曲线；边界截断及最低递增调整均记录。拟合、校准、存量守恒及回退诊断写入 `cache/prediction_diagnostics.json`。

车辆按固定ID顺序、`random.Random(seed)`抽取类型，同seed跨情景配对。公交XML及非排放处理保留。BEV车身按scenario/agent确定性哈希分配，2035沿用历史2024份额，三类电耗为0.18、0.23、0.30 kWh/km。

## 手动运行

推荐Python 3.12；依赖锁定在 `requirements-batch.txt`。正式排放阶段需要Maven和JDK 21+，并确保MATSim Maven依赖可用。Python离线处理不依赖旧10% population文件。

### Windows PowerShell

在项目根目录执行；复制代码时不要包含终端提示符 `PS C:...>`。

```powershell
py -3.12 -m venv .venv-batch
$batchPython = ".\.venv-batch\Scripts\python.exe"
& $batchPython -m pip install -r requirements-batch.txt
mvn -v

# 检查40次矩阵：不读取大数据、不写文件、不调用Java。
& $batchPython scripts/run_scenario_batch.py --dry-run

# 正式运行，默认续跑；这条命令才会启动真实排放实验。
& $batchPython scripts/run_scenario_batch.py
```

沿用已有用户目录中的JDK/Maven配置，确认 `mvn -v` 显示预期Java版本。始终使用同一个 `$batchPython`，避免误用未安装依赖的Python 3.13。

### macOS

```bash
python3.12 -m venv .venv-batch
.venv-batch/bin/python -m pip install -r requirements-batch.txt
mvn -v
.venv-batch/bin/python scripts/run_scenario_batch.py --dry-run

# 手动启动正式实验。
.venv-batch/bin/python scripts/run_scenario_batch.py
```

### 阶段、路径与续跑

以下示例中的 `python` 应替换为已安装依赖的环境解释器：

```bash
# 一次预处理：居住FSA、里程、link位置、历史汇总和最新预测。
python scripts/run_scenario_batch.py --stage prepare
# 只生成车型分配和车辆XML，不运行排放模块。
python scripts/run_scenario_batch.py --stage assign
# 使用已通过身份验证的阶段，继续排放及汇总。
python scripts/run_scenario_batch.py --stage all
# 仅选择一个情景和seed；以后可在同目录补齐其他2035运行。
python scripts/run_scenario_batch.py --scenarios 2035_bau --seeds 1
# 自定义输出目录和Java堆内存。
python scripts/run_scenario_batch.py --output-dir "/path/with spaces/batch_v3" --java-heap 4g
```

`--stage summarize`仅使用有效的分配及原始排放事件，不调用Java。`--no-resume`强制重算所选阶段，但不会绕过输入/代码身份检查。`--keep-emission-events`保留大事件文件，需要额外空间。一个输出目录同时只允许一个进程；原生文件锁兼容Windows、macOS、Linux。

同一版本、同一输入环境下，重复原命令即可续跑。修改模型、代码、输入或环境后使用新的 `--output-dir`；不要手工修改 `inputs.json` 或完成记录。新版本首次独立预处理，后续复用本目录验证成功的阶段。

## 输出与单位

每个 `2035_情景/seedN/` 保留：

| 文件 | 内容 |
| --- | --- |
| `vehicles.xml.gz`、`assignments.parquet` | 全部非公交车辆分配、agent、居住FSA、类型、日里程、电耗及回退来源；XML保留公交 |
| `emission_config.xml`、`emission.log` | 独立100%输入配置和日志 |
| `fsa_results.csv` | 按居民车辆居住FSA归属的CO₂、用电量、里程、车辆数及EV数 |
| `vehicle_results.parquet` | 每辆非公交车的warm/cold/合计CO₂、里程及电量；包括零里程车 |
| `link_results.parquet` | 全部路网link的warm/cold/合计CO₂，包含零排放link |
| `location_fsa_results.csv` | 所有来源车辆在该FSA内发生的warm/cold/合计CO₂ |
| `home_location_co2.parquet` | `origin_fsa → emission_fsa` 联合排放，保留完整零值组合 |
| `*_diagnostics.json`、`*.done.json` | 输入身份、数量/字节数、守恒及完成记录 |

所有CO₂均为 **kg/day**。新发生地和联合表的三列为 `warm_co2_kg_per_day、cold_co2_kg_per_day、co2_kg_per_day`，并含 `year、scenario、seed`。旧热力图CSV使用过t/day，后续读取本版表时需要明确除以1000，不要混淆单位。

居住FSA继续使用agent的home坐标，按EPSG:32187与边界匹配，必要时回退lookup，仍无法定位则为UNKNOWN。发生地使用link中点，与边界转换到同一CRS；公共边界取代码排序第一的FSA。无法定位的link保留为UNKNOWN，已定位的区外FSA保留实际代码。计算不依赖旧2020实验目录，也不删去绘图时排除的五个FSA。

固定FSA行集合包含研究区、实际归属及UNKNOWN，保留零值；公交排除。车辆/link/联合排放在同一遍事件扫描累计，接受 `vehicleId/vehicle` 和 `linkId/link` 字段。缺失/未知车辆或link、缺失/负数/非有限CO₂均停止并保留原始事件。

**用电量、车辆数和EV数仍按居住FSA统计。** 本次新增的发生地及联合表仅针对CO₂，不能把居住车辆数解释为当地来访车辆数。居住表的 `co2_kg_per_ev_per_day` 是全部居民车辆CO₂除以居民EV数，不是EV尾气排放。EV数包含零里程EV，分母为0时两项per-EV指标为空。日里程使用left-link事件，不额外估算首末路段。

批次根目录保留原三张表：`fsa_results_all_seeds.csv、fsa_results_seed_statistics.csv、all_fsa_totals_by_seed.csv`，并新增：

- `location_fsa_results_all_seeds.csv`
- `location_fsa_results_seed_statistics.csv`
- `home_location_co2_all_seeds.parquet`
- `home_location_co2_seed_statistics.parquet`

跨seed统计为算术均值、样本标准差ddof=1和有效样本数；per-EV指标先逐seed计算再汇总。自定义子矩阵只汇总明确选择的情景/seed；完成十seed分析时再使用完整默认命令，已完成的运行会被复用。旧绘图脚本若固定要求五情景/50次，需要显式适配新四情景数据，不能假装本次已生成2020结果。

## 守恒、清理与空间预算

每次核对warm+cold=合计，以及车辆、link、居民FSA、发生地FSA和联合表的全域CO₂总量一致。联合表逐来源行汇总匹配居民车辆排放，逐目的列汇总匹配发生地表。里程、电量及车辆数继续验证车辆/居住FSA守恒。

**五张结果表及诊断全部写入、验证并登记完成记录后，才删除本次原始emission events。** 清理后仍可续跑。任何结果表缺失或损坏，仅该次运行失效；原始事件已清理时 `--stage all` 重做该次排放，`--stage summarize`提示需先生成。写入或守恒失败保留原始事件和日志。

预计约391,816辆非公交车辆、64,749条link；以既有规模估算，永久数据约每次20–40 MiB，40次约0.8–1.6 GiB，另有预处理缓存。新增联合表为FSA组合而非车辆×link展开，远小于车辆明细。实际行数和字节数写入每次诊断。串行运行且成功后清理，建议预留10–20 GiB空间；启用保留原始事件时需要更多空间。估算不是本次正式运行的实测值。

## 验证命令

```bash
# 下列为合成数据和模型回归；不会读取完整100%交通数据或启动真实排放模块。
python -m unittest discover -s tests -p 'test_scenario_batch.py' -v
python -m unittest discover -s tests -p 'test_batch_spatial_emissions.py' -v
python -m unittest discover -s tests -p 'test_all_prediction_scenarios.py' -v
python -m unittest discover -s tests -p 'test_two_anchor_scenarios.py' -v
```

覆盖默认40次矩阵、显式REF、有效车型校准、完整拟合区间、平滑中间年份、回退、共享边界、UNKNOWN/区外、零值组合、车辆/link/FSA/联合表守恒、写入失败、损坏文件和清理后续跑，以及公交XML顺序、Windows锁和路径空格。合成全流程mock Maven/Java。真实小样例Java测试仅在显式设置 `RUN_MATSIM_BATCH_INTEGRATION=1` 后启用，本次不执行。
