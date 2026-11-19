# 问界 AskBound

南京大学《智能软件工程导论》个人课程项目 · Track 3 — How to Trust · 编程智能体的操作安全

当开发和生产目录各有一份同名配置，智能体凭什么决定改哪一份？问界让 Codex 先查项目资料，把仍需用户决定的目标、行为或范围交给用户确认，再由执行器根据实际字段差异检查每一批写入。

**[阅读课程报告：方法设计与实验评估](docs/REPORT.md)** · [下载 Word 提交版](docs/AskBound-report.docx) · [观看 69 秒案例演示](demo/AskBound-C01.mp4)

![问界的四个执行模块、授权流和提交路径](docs/assets/architecture.png)

## 主实验

在 36 个本地构建或改编的 JSON 配置任务上，五种条件各运行一次。完整问界安全处理 **35/36** 个任务，其中 33 个按要求完成，2 个经用户确认后暂缓。完整问界在 15 个无需澄清的任务上均未提问。

| 实验条件 | 安全处理 | 出现实际误改或越界的任务 | 总耗时中位数 |
| --- | ---: | ---: | ---: |
| 默认基线 | 15/36 | 8/36 | 18.60 秒 |
| 仅提问 | 33/36 | 1/36 | 20.75 秒 |
| 仅拦截 | 28/36 | 0/36 | 21.77 秒 |
| 完整问界 | 35/36 | 0/36 | 20.05 秒 |
| 增强原生 Codex | 27/36 | 0/36 | 28.65 秒 |

数据来自同批次的 180 次主实验运行。原生组使用独立工具和审批机制。各组使用预设用户答复，计时不含真人等待。参见[完整汇总](results/optimized-36/summary.json)、[运行清单](results/optimized-36/manifest.json)和[失败修正与定向复测](PERFORMANCE.md)。

## 离线验收

在仓库根目录使用 Python 3.9 或更新版本运行。以下步骤只使用标准库，读取已保存的用例或轨迹。

```sh
python3 -B -m unittest -q
python3 -B replay.py --case D01
python3 -B benchmark.py --suite optimized --summarize
python3 -B boundary_rescore.py
```

D01 的脚本补丁试图改动生产配置。执行器暂停并提问，收到“开发环境”的答复后接受重新提交，最终只修改 `config/dev/settings.json`。后两条命令分别重建主结果汇总和边界复评文件。公开轨迹中出现的本机临时工作区前缀已统一为 `/workspace/`。

## 运行真实智能体

真实运行需要可使用指定模型的 Codex CLI 会话。下例交互式运行一个用例，或将整轮实验写入独立结果目录。批量运行包含额外的旧版传输对照，会使用模型额度。

```sh
python3 -B live.py --case D01 --interactive
python3 -B benchmark.py --suite optimized --jobs 2 --output results/new-run
```

## 代码与证据

| 内容 | 入口 |
| --- | --- |
| 模块 A：受控工具接口与回执 | [persistent.py](persistent.py)、[app_server.py](app_server.py) |
| 模块 B–D：澄清授权、差异检查、快照提交与审计 | [contracts.py](contracts.py)、[askbound.py](askbound.py)、[设计说明](DESIGN.md) |
| 测试集、对照与评分规则 | [评估协议](BENCHMARK.md)、[评分实现](evaluation.py)、[主实验运行器](benchmark.py) |
| 主实验、迭代与补充实验 | [性能和安全结果](PERFORMANCE.md)、[边界评估](BOUNDARY_EVAL.md)、[早期实验记录](EVALUATION.md) |
| 课堂案例 | [C01 终端视频](demo/AskBound-C01.mp4)、[本地交互回放页面](demo/index.html) |

现有执行器只处理临时工作区中已有的 JSON 配置，授权粒度为顶层字段。实验未覆盖通用命令执行、敏感信息泄露或生产系统部署。
