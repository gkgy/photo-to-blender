# 命令与项目契约

辅助脚本不负责从图片自动推导几何。Agent 完成照片分析、主体建模和视觉判断；脚本负责保留输入、连接、取景起点、渲染和交付。普通 Python 工具用 3.11+ 标准库，`blender_workflow.py` 与来源检查助手在 Blender 内运行。将下文 python 换成通过预检的实际解释器。

以下为 PowerShell 示例。替换项目名和照片路径；变量不覆盖系统 HOME/CODEX_HOME。

```powershell
$workflowCodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
$workflowSkill = Join-Path $workflowCodexHome 'skills/photo-to-blender'
$replicaProject = Join-Path $env:USERPROFILE 'Documents/product-replica-001'
python "$workflowSkill/scripts/project_workflow.py" doctor
if ($LASTEXITCODE -ne 0) { throw "运行环境检查失败" }
python "$workflowSkill/scripts/project_workflow.py" init --project $replicaProject --title '产品照片复刻' --reference './input/photo.jpg'
```

多角度原图可重复 `--reference`。已有工程添加 `--blend-source ./input/source.blend`。工具在原路径用 Blender 检查依赖，原件逐字节复制到 `model/model_v001.blend`。有外链单图时另存 `model/input_packed.blend` 作为可迁移的工作输入。始终读取 `source_blend` 选择输入，工作输出 `blend_file` 默认为 `model/model_v002.blend`。无工程时工作输出为 v001。非空目标会拒绝初始化，续做应直接读取原项目。

## 接续锁定机位

在已有 hero 项目根目录，设置 workflowSkill 为本技能的绝对路径，先从选定检查点核对实际集合、场景、锁定相机和单位比例，再代入示例。已有 `project.json` 直接续做。下面的命令读取原版 hero 工具的清单、裁图和 `analysis/active-state.json`，核对原图与裁图哈希，沿用同一工作目录。

```sh
python "$workflowSkill/scripts/project_workflow.py" adopt-hero --project . --blend-source scene/final.blend --camera Hero_Camera --scene Scene --subject-collection Product --unit-scale-length 1
```

工具会在干净后台进程验证 .blend、场景、活动相机、单位和主体集合。新版快速版先用其 `hero_checkpoint.py --project . --seal` 登记选定证据并去掉 `--seal` 复核。接管会逐项核对 `heroHashes`、报告结论、胜出图和指标关联。未登记的旧档、预览或未锁定机位需先核实，缺少候选、胜出图或与原记录不符时用 `--selection-reason "具体依据"` 说明选择。该参数无法绕过已封存记录的冲突、哈希异常或无效 Blender 检查。没有可确认结论的旧档记为 unverified，已有 blocked 继续保留。旧版已接管的原目录可用 `project_workflow.py upgrade-hero --project .` 复核原件并备份旧清单，之后另存新派生版本。缺失原件时先从原项目恢复。

保留来源 .blend，加载它进行下一阶段，派生文件为 `model/asset_v001.blend`。按 `hero_handoff.camera` 在渲染清单中指定原锁定机位；跳过会另设灯光和活动相机的 `prepare`。在既有机位之外添加侧、后或活动部件机位。查看交接的已锁定条件、裁图和误差，再把可见问题与不可见面推定分别写入 `brief.json` 和 `reviews/review.json`。旧归档缺少上述清单时，保留已有文件，在原任务中核实来源、机位和残差后按下面的项目契约补齐信息，未经核实项记为未知。

## 项目文件

`reference/` 保存原图，`model/` 保存模型版本，`renders/` 保存视图，`reviews/` 保存评估，`logs/` 保存检查与执行记录，`delivery/` 保存按版本生成的交付。`brief.json` 记录照片分析，`project.json` 是工具共享配置。

建好主体后，将 `subject_collection` 设为只包含该物体的集合；`scene` 设为装配场景名称。`unit_scale_length=0.001` 表示 1 Blender 单位按 1 mm 解释，**继承现有工程时改为工程实际值**，不能直接把旧模型单位重设为默认值。

配置渲染清单示例：

```json
{
  "schema_version": 1,
  "title": "产品复刻",
  "unit_scale_length": 0.001,
  "subject_collection": "SUBJECT",
  "scene": "Scene",
  "blend_file": "model/model_v001.blend",
  "render_jobs": [
    {"file":"renders/01_gray.png","label":"结构灰模","scene":"Scene","camera":"WF Hero","width":720,"height":800,"kind":"gray"},
    {"file":"renders/02_hero.png","label":"整体效果","scene":"Scene","camera":"WF Hero","width":1800,"height":2000,"kind":"beauty"},
    {"file":"renders/03_side.png","label":"侧面","scene":"Scene","camera":"WF Side","width":1400,"height":1550,"kind":"beauty"}
  ]
}
```

此片段用于修改初始化结果，保留初始化生成的 `reference_images`、来源哈希等字段。阶段清单文件名不可重复。用项目内独立相对路径，优先写入 renders/。不要使用链接、父目录跳转、受保护的参考或证据目录，或覆盖任何锁定文件。需要前后对比时可另加 `baseline_image`，值为项目内上一版图片相对路径。

## 在 Blender / MCP 中执行

优先用已可调用的 Blender MCP 执行 Python。也可把以下内容写入项目 `model/run_stage.py`，使用本技能客户端：

```python
import importlib.util, os
from pathlib import Path
skill_scripts = Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex')))/'skills'/'photo-to-blender'/'scripts'
spec = importlib.util.spec_from_file_location('photo_to_blender_runtime', skill_scripts/'blender_workflow.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)
# 当前 Blender 中应已加载本项目的模型；先检查，保护之前未保存的工程。
result = runtime.run(WORKFLOW_PROJECT, 'render', stage='gray', overwrite_derived=True)
print(result)
```

```powershell
python "$workflowSkill/scripts/project_workflow.py" mcp-info
python "$workflowSkill/scripts/project_workflow.py" mcp --project $replicaProject --script "$replicaProject/model/run_stage.py" --timeout 900
```

客户端预置 `WORKFLOW_PROJECT`，固定连接本机，脚本只从项目或本技能 scripts 目录读取。其他 MCP 工具不会自动预置该变量，需在自己的代码中明确项目路径。示例按文件加载当前工具版本，避免长驻 Blender 使用旧模块缓存。不要把整个工具文件当作顶层代码 exec 后又调用函数。

首次需要通用灯光/相机时调用 `run(project, 'prepare')`；它要求已有非空主体集合，保存派生工程，且会把活动相机设为 WF Hero。相机是自动取景的正交起点，之后仍需人工对图校正透视与角度。已有用户灯会保留并报告，因此 prepare 不是清空式布光器。

接续渲染已存在的、由工作流标记的派生文件，使用 `overwrite_derived=True`。该参数只表示本次允许覆盖这个项目派生版本，不允许覆盖 source_blend 或原图。需要保留一个检查点时先把 blend_file 改成下一个未存在版本。

灰模阶段用 `stage='gray'`；结构收敛后用 `stage='beauty'`；`all` 仅在全部视图都需要刷新时使用。默认沿用场景渲染引擎和设备；GPU 选择应以当前 Blender 检测到的设备为准。

## 按视图和帧补渲

每个需检查的视图或动画帧用一个清单项和独立 PNG 路径。有动画时可指定整数 `"frame": 12`，省略则沿用当前帧及子帧。显式 camera 优先于切镜标记，省略 camera 保留时间线意图。多场景项目在每个清单项填对应的 `scene`。工具在目标场景上下文求值，从相机世界矩阵记录实际位置与 XYZ 欧拉角（弧度），同时保留原矩阵、镜头和偏移，并核实渲染前后的机位、帧与场景。冲突时保留旧图并记录失败。先选一个代表视图试渲，读取返回日志中的 `elapsed_seconds`；单项耗时不含进程启动和工程保存，估算总预算时另计。运动快、遮挡变化处增加连续帧，最终尺寸提高后重新抽测。

```sh
blender --background --factory-startup --disable-autoexec model/asset_v001.blend --python-exit-code 1 --python "$workflowSkill/scripts/blender_workflow.py" -- --project . --action render --only renders/orbit_0012.png --overwrite-derived || exit 1
```

`--only` 接受项目清单中的精确文件名，可重复使用；MCP 对应参数是 `only=["renders/orbit_0012.png"]`。帧号、相机、尺寸、耗时和结果哈希写入本次渲染日志。修改几何或材质后，重新判断哪些机位及帧也受影响。模拟、缓存与运动模糊可能影响相邻帧，确认范围后重算。干净后台命令可直接补渲同一版本。运行建模脚本或从 MCP 调用时，渲染前先保存派生工程，并将新哈希记入每项记录。单次只允许一个写入者。

## 独立重新打开与打包

后台重开只加载磁盘上的派生工程，使用工厂设置并禁止自动执行。不要把建模、帧修改或其他脚本串进这次检查。先做真实视觉复核并按[评估说明](review.md)更新 review.json，再登记本轮评估。

```powershell
$workflowBlender = $env:BLENDER_EXE
$cfg = Get-Content -Raw -Encoding UTF8 "$replicaProject/project.json" | ConvertFrom-Json
$blend = Join-Path $replicaProject $cfg.blend_file
& $workflowBlender --background --factory-startup --disable-autoexec $blend --python-exit-code 1 --python "$workflowSkill/scripts/blender_workflow.py" -- --project $replicaProject --action inspect
if ($LASTEXITCODE -ne 0) { throw "重开检查失败，不使用旧日志" }
python "$workflowSkill/scripts/deliver_workflow.py" --project $replicaProject --record-review
if ($LASTEXITCODE -ne 0) { throw "评估范围未登记" }
python "$workflowSkill/scripts/deliver_workflow.py" --project $replicaProject
if ($LASTEXITCODE -ne 0) { throw "本次未交付" }
```

检查本次 `logs/blender_inspection.json` 的 `fresh_background`、工程哈希和 dependencies。仅在获准随包提供的前提下处理外链。普通 FILE 单图随派生工程内嵌，缺图应恢复原件。链接库、字体、序列、UDIM 和缓存等需单独检查。无法验证可迁移性时保留草稿，未完成评估也只用 `--draft`。原版缺少逐项记录的图片需重渲后才能正式打包。

工具核对 `logs/render_index.json` 中各图最近记录、完整 PNG、工程及配置哈希，核对当前评估范围。每次生成新目录、离线对比页、文件清单和 ZIP，位置记录在 `delivery/latest.json`。来源工程仅在 provenance 中留相对路径与哈希，不随包复制。原报告的历史绝对路径只作追溯，以清单内的项目相对路径查证。解压到独立目录，按新根路径运行上述 inspect，读回依赖，再用 `--only` 抽渲原机位并与保留图按 RGBA 比较。保留原 ZIP。若另存新版本，先将 `blend_file` 改为未占用的路径，仍加载旧派生工程，补渲后按最新版本重新检查和评估。
