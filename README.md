我构建了一个多Agent协作的游戏场景制作流程，包括：
需求解析Agent（拆解地编需求）
资产生成Agent（生成模型与贴图）
风格校验Agent（保证统一美术风格）
引擎导入Agent（自动导入Unity并生成Prefab）
安装依赖
pip install -r requirements.txt
只生成资源包
python multi_agent_pipeline.py --request "赛博朋克街道，有6栋建筑、8盏路灯、4块霓虹广告牌" --out ./output
生成内容大概是
output/
└─ cyberpunk_street_xxxxxxxx/
   ├─ meshes/
   ├─ textures/
   ├─ meta/
   ├─ unity/
   │  └─ MultiAgentSceneImporter.cs
   ├─ scene_plan.json
   ├─ manifest.json
   └─ pipeline_log.jsonl
自动复制到 Unity 工程
python multi_agent_pipeline.py ^
  --request "国风江南园林，有池塘、小桥、亭子、树和灯笼" ^
  --out ./output ^
  --unity-project "D:/UnityProjects/MyGame"
然后打开 Unity，点击：Tools / Multi-Agent Scene / Import From Selected Or Latest Manifest
系统会自动读取 manifest.json导入 OBJ 模型导入 PNG 贴图生成材质摆放场景对象生成 Prefab
这套代码已经包含完整的：pipeline 自动流转 多Agent分工 风格控制 资源生成 Unity自动导入 Prefab生成 效率指标统计 日志记录
！！如果后面要把“资产生成Agent”升级成调用 Stable Diffusion、Tripo、Meshy、Blender Python，可以继续把对应接口接进去。
