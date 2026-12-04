# 源码包发布与部署边界

当前维护源码位于 `packages/video-v1.6.0/`，版本从包内 `VERSION` 读取。日常功能和文档修改不刷新库存、不创建 tag、不部署。旧版本及索引实验保留在 Git 历史，需要时恢复到独立目录。

## 恢复历史源码到独立目录

`video-v1.4.0`、`video-v1.5.0`、`video-v1.5.1`、`video-v1.5.2`、`video-v1.5.4` 和 `video-v1.5.5` 的完整源码保留在提交 `6e62033d65798fd1db1e704c141c7bfab7c90df3` 中。当前工作树不再包含这些目录；已有 `releases/` 附件不受影响。恢复源码不代表安装、部署或真实成片验收。

在仓库根目录使用 PowerShell 7 执行。先选择一个**尚不存在、位于仓库外**的目录；下面会保留导出的 tar 文件，避免覆盖现有文件。若本地缺少这个历史提交，需先取得包含该提交的 Git 历史。

~~~powershell
$restoreRoot = 'D:\jy-history-6e62033'
$sourceCommit = '6e62033d65798fd1db1e704c141c7bfab7c90df3'
if (Test-Path -LiteralPath $restoreRoot) { throw '恢复目录已存在，请换一个新目录。' }
git cat-file -e "${sourceCommit}^{commit}"
if ($LASTEXITCODE -ne 0) { throw '本地缺少历史提交，请先取得对应 Git 历史。' }
New-Item -ItemType Directory -Path $restoreRoot -ErrorAction Stop | Out-Null
$archiveTar = Join-Path $restoreRoot 'historical-packages.tar'
git -c core.autocrlf=false -c core.eol=lf archive --format=tar "--output=$archiveTar" $sourceCommit -- `
  packages/video-v1.4.0 packages/video-v1.5.0 packages/video-v1.5.1 `
  packages/video-v1.5.2 packages/video-v1.5.4 packages/video-v1.5.5
if ($LASTEXITCODE -ne 0) { throw '历史源码导出失败。' }
tar -xf $archiveTar -C $restoreRoot
if ($LASTEXITCODE -ne 0) { throw '历史源码解压失败。' }
~~~

命令级关闭自动换行转换，避免 Windows 的 `core.autocrlf` 改变文件字节。本次用上述参数核对 933 个文件，均与该提交的 Git 对象一致。恢复后六个目录位于 `$restoreRoot\packages\`；旧版依赖、历史清单和运行环境仍需按各版本说明单独核对，不能覆盖当前维护包或生产安装。[决策与取舍](adr/0018-historical-package-archive.md)

## 当前包的唯一发布入口

从 packages/video-v1.6.0 执行：

~~~powershell
uv sync --frozen
# 局部交付迭代；输出必须是包外且尚不存在的目录。
uv run --frozen python -X utf8 -m tools.release_package build --output $deliveryOutput --checks delivery
# 发版候选；在全新解压副本运行完整回归。
uv run --frozen python -X utf8 -m tools.release_package build --output $releaseOutput --checks full
~~~

合包工具生成单份文件路径库存、ZIP、测试日志与收据；解压用 ZIP CRC 检查，保留一份 ZIP SHA256 供下载核对。当前包不生成逐文件 SHA 清单或源码树 hash。

~~~powershell
uv run --frozen python -X utf8 -m tools.release_package verify --package $unpackedPackage
~~~

verify 核对版本、必需文件、目录库存与路径边界，不证明真实画面/字幕质量。已有输出目录不覆盖；失败后保留结果用于检查，并选择新输出目录重试。

工具的完整合同见[已验证修复合包说明](../packages/video-v1.6.0/doubao-jianying-orchestrator/references/validated_fix_to_release.md)。

## 候选检查与 GitHub Release

1. 先按[测试策略](test.md)完成定向回归、架构检查与独立审阅，修正收敛后再冻结候选；涉及媒体时先准备工具并记录实际执行数和 skip 原因。
2. 将待发布代码提交后，对同一候选执行 full 合包，在全新解压目录完成最终一次本地全量；无需紧邻再在开发树重复同一套。源码修改后按影响范围补验，不能沿用旧包结果。安装只跑必要入口、依赖、库存及实际案例检查，不另起完整 discover。见 ADR 0011。
3. 核对 VERSION、路径型 release-manifest、包内容与发布说明；只有准备发布或实际文件库存变化需要时才更新相应库存，不为普通修改增加身份门槛。
4. 准备 tag、对应 ZIP、下载核对文件及说明，明确候选、预发布或正式状态；发布按本次授权执行。
5. 同步根 README 的下载入口与 [RELEASES](RELEASES.md)，把可下载附件与当前功能分支区分。

附件、tag 和发布说明必须对应同一候选。合包成功仅证明源码包可重建；生产运行身份以部署机器回读为准。

## 生产安装与实际交付

部署是单独动作：先保留在用配置和任务结果、安排现有批次，再核对实际安装文件及 ACTIVE_VIDEO_RUNTIME.json；源码合并不会自动升级运行机器。日常开发不注册计划任务、不启动真实队列、不读写业务表或 NAS。

安装后可显式核对候选库存中每个文件在两处执行面的实际字节：

~~~powershell
uv run --frozen python -X utf8 -m tools.delivery_runtime --package $candidatePackage --pipeline $pipelineRoot --skills $skillsRoot --all-declared
~~~

该命令只读，退出码0表示声明文件与候选一致，2表示阻断；相同VERSION不能掩盖源码差异。空/坏库存、重复路径、Windows路径别名及逃逸、候选缺文件均拒绝。默认不传`--all-declared`时仍只核对原有交付依赖范围。全量模式不扫描未声明的额外文件、不校验外置后端或私有配置，也不更新ACTIVE；候选库存完整性仍由上述release_package verify验证。已授权的宿主定制应先纳入明确的安装候选，不能通过忽略差异伪造一致。此检查不是成片质量门禁，不生成新逐文件哈希清单。

正式任务交付仍需 tools/acceptance 的四项当前证据全部 PASS：INPUT-IDENTITY、RUNTIME-IDENTITY、DRAFT-PACKAGE、VISUAL-QC。独立 QC 必须绑定实际草稿和素材；preview、超时和旧报告不能转正。共享交付继续检查实际媒体引用及可读性。

真实画面、口播、字幕与草稿可编辑性按实际观察单独记录。Windows 打开、编辑和播放结果不能由源码测试数量、包库存或 ZIP hash 推断。运行入口与恢复方式见 [Windows 流水线](windows-pipeline.md)。

## 历史记录

旧包的 PACKAGE_CONTENTS.sha256 和手工 PowerShell 清单流程仅是历史合同，记录保留在 [RELEASES](RELEASES.md) 和 Git 历史中的对应包内，不用于当前包发布。不得为重整仓库而重写历史、第三方 vendor 或已有生产草稿。

