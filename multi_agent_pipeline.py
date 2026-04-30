#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
多Agent协同游戏场景制作自动化系统

Agent:
1. 需求解析Agent：自然语言 -> 结构化场景地编需求
2. 资产生成Agent：生成占位模型OBJ + 贴图PNG + 元数据
3. 风格校验Agent：校验统一风格、色板、文件完整性、规模约束
4. 引擎导入Agent：生成Unity Manifest，并可自动复制到Unity工程，安装Editor导入脚本

运行示例：
python multi_agent_pipeline.py --request "赛博朋克街道，有6栋建筑、8盏路灯、4块霓虹广告牌" --out ./output

如果要自动复制到Unity工程：
python multi_agent_pipeline.py --request "赛博朋克街道，有6栋建筑、8盏路灯、4块霓虹广告牌" --out ./output --unity-project "D:/UnityProjects/MyGame"

可选LLM需求解析：
set OPENAI_API_KEY=你的key
python multi_agent_pipeline.py --request "..." --use-llm
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import math
import os
import random
import re
import shutil
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = None
    ImageDraw = None


# ============================================================
# Unity Editor C# Script，会由Python自动写入Unity工程 Assets/Editor
# ============================================================

UNITY_EDITOR_SCRIPT = r'''
#if UNITY_EDITOR
using UnityEngine;
using UnityEditor;
using System;
using System.IO;
using System.Text;

public class MultiAgentSceneImporter : EditorWindow
{
    [MenuItem("Tools/Multi-Agent Scene/Import From Selected Or Latest Manifest")]
    public static void ImportSelectedOrLatest()
    {
        AssetDatabase.Refresh();

        string path = "";
        if (Selection.activeObject != null)
        {
            path = AssetDatabase.GetAssetPath(Selection.activeObject);
        }

        if (string.IsNullOrEmpty(path) || !path.EndsWith("manifest.json"))
        {
            path = FindLatestManifest();
        }

        if (string.IsNullOrEmpty(path))
        {
            EditorUtility.DisplayDialog(
                "Multi-Agent Scene",
                "没有找到 manifest.json。请确认资源位于 Assets/AI_Generated/<scene_id>/manifest.json",
                "OK"
            );
            return;
        }

        ImportManifest(path);
    }

    private static string FindLatestManifest()
    {
        if (!AssetDatabase.IsValidFolder("Assets/AI_Generated"))
        {
            return "";
        }

        string[] guids = AssetDatabase.FindAssets("manifest", new[] { "Assets/AI_Generated" });

        string latest = "";
        DateTime latestTime = DateTime.MinValue;

        foreach (string guid in guids)
        {
            string path = AssetDatabase.GUIDToAssetPath(guid);
            if (!path.EndsWith("manifest.json")) continue;

            string abs = Path.Combine(Directory.GetCurrentDirectory(), path);
            if (!File.Exists(abs)) continue;

            DateTime t = File.GetLastWriteTime(abs);
            if (t > latestTime)
            {
                latestTime = t;
                latest = path;
            }
        }

        return latest;
    }

    private static void ImportManifest(string manifestPath)
    {
        string absManifestPath = Path.Combine(Directory.GetCurrentDirectory(), manifestPath);
        if (!File.Exists(absManifestPath))
        {
            EditorUtility.DisplayDialog("Multi-Agent Scene", "Manifest不存在：" + manifestPath, "OK");
            return;
        }

        string json = File.ReadAllText(absManifestPath);
        MASceneManifest manifest = JsonUtility.FromJson<MASceneManifest>(json);

        if (manifest == null || manifest.assets == null)
        {
            EditorUtility.DisplayDialog("Multi-Agent Scene", "Manifest解析失败：" + manifestPath, "OK");
            return;
        }

        string rootName = "AI_" + manifest.scene_id;
        GameObject oldRoot = GameObject.Find(rootName);

        if (oldRoot != null)
        {
            bool replace = EditorUtility.DisplayDialog(
                "Multi-Agent Scene",
                "场景中已存在 " + rootName + "，是否替换？",
                "替换",
                "取消"
            );

            if (!replace) return;
            GameObject.DestroyImmediate(oldRoot);
        }

        GameObject root = new GameObject(rootName);

        EnsureUnityFolder("Assets/AI_Generated");
        EnsureUnityFolder("Assets/AI_Generated/" + manifest.scene_id);
        EnsureUnityFolder("Assets/AI_Generated/" + manifest.scene_id + "/Materials");

        int created = 0;

        foreach (MAAssetEntry entry in manifest.assets)
        {
            if (entry == null) continue;

            GameObject go = null;

            if (!string.IsNullOrEmpty(entry.model_path))
            {
                GameObject model = AssetDatabase.LoadAssetAtPath<GameObject>(entry.model_path);
                if (model != null)
                {
                    go = PrefabUtility.InstantiatePrefab(model) as GameObject;
                }
            }

            if (go == null)
            {
                go = GameObject.CreatePrimitive(ToUnityPrimitive(entry.primitive_type));
            }

            go.name = string.IsNullOrEmpty(entry.name) ? entry.id : entry.name;
            go.transform.SetParent(root.transform);
            go.transform.position = ToVector3(entry.position, Vector3.zero);
            go.transform.eulerAngles = ToVector3(entry.rotation, Vector3.zero);
            go.transform.localScale = ToVector3(entry.scale, Vector3.one);

            Material mat = BuildMaterial(manifest, entry);
            ApplyMaterialRecursive(go, mat);

            created++;
        }

        SetupDefaultLightAndCamera();

        string prefabPath = "Assets/AI_Generated/" + manifest.scene_id + "/" + manifest.scene_id + "_Scene.prefab";
        PrefabUtility.SaveAsPrefabAsset(root, prefabPath);

        AssetDatabase.SaveAssets();
        AssetDatabase.Refresh();

        EditorUtility.DisplayDialog(
            "Multi-Agent Scene",
            "导入完成！\n" +
            "Manifest: " + manifestPath + "\n" +
            "生成对象数量: " + created + "\n" +
            "Prefab: " + prefabPath,
            "OK"
        );
    }

    private static PrimitiveType ToUnityPrimitive(string primitive)
    {
        if (string.IsNullOrEmpty(primitive)) return PrimitiveType.Cube;

        primitive = primitive.ToLower();

        if (primitive.Contains("sphere")) return PrimitiveType.Sphere;
        if (primitive.Contains("cylinder")) return PrimitiveType.Cylinder;
        if (primitive.Contains("plane")) return PrimitiveType.Plane;
        if (primitive.Contains("quad")) return PrimitiveType.Quad;

        return PrimitiveType.Cube;
    }

    private static Vector3 ToVector3(float[] arr, Vector3 fallback)
    {
        if (arr == null || arr.Length < 3) return fallback;
        return new Vector3(arr[0], arr[1], arr[2]);
    }

    private static Material BuildMaterial(MASceneManifest manifest, MAAssetEntry entry)
    {
        string matFolder = "Assets/AI_Generated/" + manifest.scene_id + "/Materials";
        EnsureUnityFolder(matFolder);

        string matPath = matFolder + "/" + Sanitize(entry.id) + ".mat";
        Material mat = AssetDatabase.LoadAssetAtPath<Material>(matPath);

        Shader shader = Shader.Find("Universal Render Pipeline/Lit");
        if (shader == null) shader = Shader.Find("Standard");

        if (mat == null)
        {
            mat = new Material(shader);
            AssetDatabase.CreateAsset(mat, matPath);
        }

        Color color = Color.white;
        if (!string.IsNullOrEmpty(entry.color))
        {
            ColorUtility.TryParseHtmlString(entry.color, out color);
        }

        if (mat.HasProperty("_BaseColor"))
        {
            mat.SetColor("_BaseColor", color);
        }
        else
        {
            mat.color = color;
        }

        if (!string.IsNullOrEmpty(entry.texture_path))
        {
            Texture2D tex = AssetDatabase.LoadAssetAtPath<Texture2D>(entry.texture_path);
            if (tex != null)
            {
                mat.mainTexture = tex;
                if (mat.HasProperty("_BaseMap"))
                {
                    mat.SetTexture("_BaseMap", tex);
                }
            }
        }

        string style = manifest.style == null ? "" : manifest.style.ToLower();
        string assetType = entry.asset_type == null ? "" : entry.asset_type.ToLower();

        bool cyber = style.Contains("cyber") || style.Contains("赛博");
        bool emissive = assetType.Contains("lamp") ||
                        assetType.Contains("light") ||
                        assetType.Contains("billboard") ||
                        assetType.Contains("sign");

        if (cyber && emissive)
        {
            mat.EnableKeyword("_EMISSION");
            if (mat.HasProperty("_EmissionColor"))
            {
                mat.SetColor("_EmissionColor", color * 1.8f);
            }
        }

        EditorUtility.SetDirty(mat);
        return mat;
    }

    private static void ApplyMaterialRecursive(GameObject go, Material mat)
    {
        if (go == null || mat == null) return;

        Renderer[] renderers = go.GetComponentsInChildren<Renderer>();
        foreach (Renderer r in renderers)
        {
            r.sharedMaterial = mat;
        }
    }

    private static void SetupDefaultLightAndCamera()
    {
        if (GameObject.FindObjectOfType<Light>() == null)
        {
            GameObject lightObj = new GameObject("AI_Directional_Light");
            Light light = lightObj.AddComponent<Light>();
            light.type = LightType.Directional;
            light.intensity = 1.2f;
            lightObj.transform.eulerAngles = new Vector3(50, -30, 0);
        }

        if (Camera.main == null)
        {
            GameObject camObj = new GameObject("AI_Main_Camera");
            Camera cam = camObj.AddComponent<Camera>();
            camObj.tag = "MainCamera";
            camObj.transform.position = new Vector3(0, 10, -18);
            camObj.transform.eulerAngles = new Vector3(30, 0, 0);
            cam.fieldOfView = 55;
        }
    }

    private static void EnsureUnityFolder(string folder)
    {
        folder = folder.Replace("\\", "/");

        if (folder == "Assets") return;
        if (AssetDatabase.IsValidFolder(folder)) return;

        string parent = Path.GetDirectoryName(folder);
        if (string.IsNullOrEmpty(parent)) parent = "Assets";
        parent = parent.Replace("\\", "/");

        string name = Path.GetFileName(folder);

        EnsureUnityFolder(parent);

        if (!AssetDatabase.IsValidFolder(folder))
        {
            AssetDatabase.CreateFolder(parent, name);
        }
    }

    private static string Sanitize(string value)
    {
        if (string.IsNullOrEmpty(value)) return "asset";

        StringBuilder sb = new StringBuilder();
        foreach (char c in value)
        {
            if (char.IsLetterOrDigit(c) || c == '_' || c == '-')
                sb.Append(c);
            else
                sb.Append('_');
        }

        return sb.ToString();
    }
}

[Serializable]
public class MASceneManifest
{
    public string scene_id;
    public string scene_name;
    public string style;
    public string scene_type;
    public string original_request;
    public string[] palette;
    public MAAssetEntry[] assets;
    public MAValidationReport validation;
    public MAMetrics metrics;
}

[Serializable]
public class MAAssetEntry
{
    public string id;
    public string name;
    public string asset_type;
    public string primitive_type;
    public string model_path;
    public string texture_path;
    public string color;
    public float[] position;
    public float[] rotation;
    public float[] scale;
    public string[] tags;
    public string prompt;
}

[Serializable]
public class MAValidationReport
{
    public bool passed;
    public float score;
    public int issue_count;
    public int auto_fixed_count;
}

[Serializable]
public class MAMetrics
{
    public int asset_count;
    public float manual_minutes_estimated;
    public float ai_minutes_estimated;
    public float efficiency_gain_percent;
    public float elapsed_seconds;
}
#endif
'''


# ============================================================
# 数据结构
# ============================================================

@dataclass
class AssetSpec:
    id: str
    name: str
    asset_type: str
    primitive_type: str
    position: List[float]
    rotation: List[float]
    scale: List[float]
    color: str
    tags: List[str] = field(default_factory=list)
    prompt: str = ""


@dataclass
class ScenePlan:
    scene_id: str
    scene_name: str
    original_request: str
    style: str
    scene_type: str
    palette: List[str]
    assets: List[AssetSpec]
    notes: str = ""


@dataclass
class GeneratedAsset:
    spec: AssetSpec
    model_path: str
    texture_path: str
    poly_count: int
    status: str = "ok"


@dataclass
class PipelineContext:
    request: str
    out_dir: Path
    use_llm: bool = False
    unity_project: Optional[Path] = None
    seed: int = 42

    scene_dir: Optional[Path] = None
    plan: Optional[ScenePlan] = None
    generated_assets: List[GeneratedAsset] = field(default_factory=list)
    validation_report: Dict[str, Any] = field(default_factory=dict)
    metrics: Dict[str, Any] = field(default_factory=dict)
    manifest_path: Optional[Path] = None
    logs: List[Dict[str, Any]] = field(default_factory=list)

    def log(self, agent: str, event: str, data: Optional[Dict[str, Any]] = None) -> None:
        line = {
            "time": now_iso(),
            "agent": agent,
            "event": event,
            "data": make_jsonable(data or {})
        }
        self.logs.append(line)
        print(f"[{line['time']}] {agent} -> {event}")


# ============================================================
# 工具函数
# ============================================================

def now_iso() -> str:
    return datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"


def make_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj

    if isinstance(obj, Path):
        return str(obj)

    if dataclasses.is_dataclass(obj):
        return make_jsonable(dataclasses.asdict(obj))

    if isinstance(obj, dict):
        return {str(k): make_jsonable(v) for k, v in obj.items()}

    if isinstance(obj, (list, tuple)):
        return [make_jsonable(v) for v in obj]

    return str(obj)


def save_json(obj: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(make_jsonable(obj), ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def safe_filename(value: str, fallback: str = "asset") -> str:
    value = str(value).strip()
    value = re.sub(r"[^A-Za-z0-9_\-]+", "_", value)
    value = value.strip("_")
    return value or fallback


def stable_int(value: str) -> int:
    return int(hashlib.sha1(value.encode("utf-8")).hexdigest()[:8], 16)


def make_scene_id(style: str, scene_type: str, request: str) -> str:
    h = hashlib.sha1(request.encode("utf-8")).hexdigest()[:8]
    return safe_filename(f"{style}_{scene_type}_{h}").lower()


def clamp(value: int, lo: int = 0, hi: int = 255) -> int:
    return max(lo, min(hi, int(value)))


def clamp_rgb(rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    return tuple(clamp(v) for v in rgb)


def normalize_hex(value: str, default: str = "#FFFFFF") -> str:
    s = str(value).strip()
    if not s:
        return default.upper()

    if not s.startswith("#"):
        s = "#" + s

    if re.fullmatch(r"#[0-9a-fA-F]{6}", s):
        return s.upper()

    if re.fullmatch(r"#[0-9a-fA-F]{3}", s):
        return "#" + "".join([c * 2 for c in s[1:]]).upper()

    return default.upper()


def hex_to_rgb(value: str) -> Tuple[int, int, int]:
    value = normalize_hex(value)
    return int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16)


def rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    rgb = clamp_rgb(rgb)
    return "#{:02X}{:02X}{:02X}".format(rgb[0], rgb[1], rgb[2])


def color_distance(a: Tuple[int, int, int], b: Tuple[int, int, int]) -> float:
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def nearest_palette_hex(color_hex: str, palette: List[str]) -> Tuple[str, float]:
    color = hex_to_rgb(color_hex)
    palette_rgbs = [hex_to_rgb(p) for p in palette]
    nearest = min(palette_rgbs, key=lambda p: color_distance(color, p))
    return rgb_to_hex(nearest), color_distance(color, nearest)


def contains_any(text: str, keywords: List[str]) -> bool:
    lower = text.lower()
    return any(k.lower() in lower for k in keywords)


CN_NUM = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def chinese_to_int(value: str) -> Optional[int]:
    value = value.strip()
    if not value:
        return None

    if value in CN_NUM:
        return CN_NUM[value]

    if "十" in value:
        left, right = value.split("十", 1)
        tens = CN_NUM.get(left, 1) if left else 1
        ones = CN_NUM.get(right, 0) if right else 0
        return tens * 10 + ones

    total = 0
    for ch in value:
        if ch not in CN_NUM:
            return None
        total = total * 10 + CN_NUM[ch]
    return total


def parse_count_for_keywords(
    text: str,
    keywords: List[str],
    default: Optional[int] = None
) -> Optional[int]:
    """
    支持：
    - 6栋建筑
    - 八盏路灯
    - 4块霓虹广告牌
    - building 6
    - 6 buildings
    """
    lower = text.lower()
    cn_chars = "一二两三四五六七八九十"
    unit = r"(?:个|座|栋|盏|棵|块|条|面|组|只|颗|处|片|根|台|张)?"
    gap = r"(?:[\w\u4e00-\u9fff]{0,8}\s*)?"

    for kw in keywords:
        kw_re = re.escape(kw.lower())

        patterns = [
            rf"(\d+)\s*{unit}\s*{gap}{kw_re}s?",
            rf"([{cn_chars}]+)\s*{unit}\s*{gap}{kw_re}",
            rf"{kw_re}s?\s*(\d+)\s*{unit}",
            rf"{kw_re}\s*([{cn_chars}]+)\s*{unit}",
        ]

        for pattern in patterns:
            m = re.search(pattern, lower)
            if not m:
                continue

            raw = m.group(1)
            if raw.isdigit():
                return max(0, min(200, int(raw)))

            cn = chinese_to_int(raw)
            if cn is not None:
                return max(0, min(200, cn))

    return default


def spread(index: int, count: int, span: float) -> float:
    if count <= 1:
        return 0.0
    return -span / 2.0 + span * index / float(count - 1)


def vec3(values: List[float]) -> List[float]:
    return [round(float(values[0]), 3), round(float(values[1]), 3), round(float(values[2]), 3)]


def ensure_vec3(value: Any, default: List[float]) -> List[float]:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return vec3([float(value[0]), float(value[1]), float(value[2])])
        except Exception:
            return list(default)
    return list(default)


# ============================================================
# 风格预设
# ============================================================

STYLE_PRESETS: Dict[str, Dict[str, Any]] = {
    "cyberpunk": {
        "cn": "赛博朋克",
        "keywords": ["赛博", "cyber", "cyberpunk", "霓虹", "neon"],
        "palette": ["#0B1026", "#7C3AED", "#06B6D4", "#F472B6", "#FDE047"],
    },
    "medieval": {
        "cn": "中世纪",
        "keywords": ["中世纪", "medieval", "城堡", "骑士", "石墙"],
        "palette": ["#3B2F2F", "#6B4F3A", "#A78B71", "#C2B280", "#4B5563"],
    },
    "ancient_chinese": {
        "cn": "国风中式",
        "keywords": ["国风", "中式", "古风", "江南", "园林", "唐风", "宋风"],
        "palette": ["#8C1D18", "#D6B56D", "#2F4F3A", "#E8D8B0", "#1F2933"],
    },
    "sci_fi": {
        "cn": "科幻",
        "keywords": ["科幻", "太空", "sci-fi", "scifi", "space", "未来"],
        "palette": ["#111827", "#2563EB", "#38BDF8", "#E5E7EB", "#A855F7"],
    },
    "cartoon": {
        "cn": "卡通低多边形",
        "keywords": ["卡通", "低多边形", "low poly", "cartoon", "可爱"],
        "palette": ["#60A5FA", "#34D399", "#FBBF24", "#F87171", "#F9FAFB"],
    },
    "stylized": {
        "cn": "风格化",
        "keywords": [],
        "palette": ["#2D3250", "#F6B17A", "#7077A1", "#5C8374", "#F4F1DE"],
    },
}


SCENE_TYPE_CN = {
    "street": "街道",
    "garden": "园林",
    "castle": "城堡",
    "interior": "室内",
    "default": "场景",
}


def detect_style(request: str) -> Tuple[str, Dict[str, Any]]:
    lower = request.lower()
    for key, cfg in STYLE_PRESETS.items():
        for kw in cfg["keywords"]:
            if kw.lower() in lower:
                return key, cfg
    return "stylized", STYLE_PRESETS["stylized"]


def detect_scene_type(request: str, style_key: str) -> str:
    if contains_any(request, ["街", "街道", "道路", "城市", "公路", "street", "road", "city"]):
        return "street"

    if contains_any(request, ["花园", "森林", "园林", "庭院", "江南", "湖", "池塘", "garden", "forest"]):
        return "garden"

    if contains_any(request, ["城堡", "地牢", "地下城", "dungeon", "castle"]):
        return "castle"

    if contains_any(request, ["室内", "房间", "大厅", "interior", "room", "hall"]):
        return "interior"

    if style_key == "cyberpunk":
        return "street"

    if style_key == "ancient_chinese":
        return "garden"

    return "default"


def infer_primitive(asset_type: str) -> str:
    s = asset_type.lower()

    if any(k in s for k in ["road", "ground", "floor", "water", "plane", "地面", "道路", "水面"]):
        return "plane"

    if any(k in s for k in ["lamp", "light", "pillar", "column", "trunk", "tower", "柱", "灯", "树干", "塔"]):
        return "cylinder"

    if any(k in s for k in ["sphere", "canopy", "crown", "ball", "树冠", "球", "叶"]):
        return "sphere"

    if any(k in s for k in ["rock", "stone", "pyramid", "roof", "石", "岩", "屋顶"]):
        return "pyramid"

    return "cube"


# ============================================================
# Agent基类
# ============================================================

class Agent:
    name = "BaseAgent"

    def run(self, ctx: PipelineContext) -> PipelineContext:
        raise NotImplementedError


# ============================================================
# 可选LLM Client
# ============================================================

class OpenAICompatibleClient:
    """
    兼容 OpenAI 风格接口。
    环境变量：
    OPENAI_API_KEY
    OPENAI_BASE_URL 默认 https://api.openai.com/v1
    OPENAI_MODEL 默认 gpt-4o-mini
    """

    def chat_json(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY 未配置")

        base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"

        model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        url = base + "/chat/completions"

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"}
        }

        req = urllib.request.Request(
            url=url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST"
        )

        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))

        content = result["choices"][0]["message"]["content"]
        return json.loads(extract_json(content))


def extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        return text

    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        raise ValueError("LLM输出中没有JSON对象")

    return m.group(0)


# ============================================================
# 需求解析Agent
# ============================================================

class RequirementParserAgent(Agent):
    name = "需求解析Agent"

    def run(self, ctx: PipelineContext) -> PipelineContext:
        ctx.log(self.name, "start", {"use_llm": ctx.use_llm})

        plan = None

        if ctx.use_llm:
            try:
                plan = self._parse_with_llm(ctx.request)
                ctx.log(self.name, "llm_parse_success", {"assets": len(plan.assets)})
            except Exception as e:
                ctx.log(self.name, "llm_fallback_to_rules", {"error": str(e)})
                plan = None

        if plan is None:
            plan = self._parse_by_rules(ctx.request, ctx.seed)
            ctx.log(self.name, "rule_parse_success", {"assets": len(plan.assets)})

        ctx.plan = plan
        ctx.log(
            self.name,
            "scene_plan_created",
            {
                "scene_id": plan.scene_id,
                "scene_name": plan.scene_name,
                "style": plan.style,
                "scene_type": plan.scene_type,
                "asset_count": len(plan.assets)
            }
        )

        return ctx

    def _parse_with_llm(self, request: str) -> ScenePlan:
        client = OpenAICompatibleClient()

        system = (
            "你是游戏场景地编需求解析Agent。"
            "你需要把自然语言需求拆解成结构化JSON。"
            "只输出JSON，不要输出解释。"
        )

        user = f"""
用户需求：
{request}

请输出JSON，格式如下：
{{
  "scene_name": "中文场景名",
  "style": "cyberpunk / medieval / ancient_chinese / sci_fi / cartoon / stylized",
  "scene_type": "street / garden / castle / interior / default",
  "palette": ["#RRGGBB"],
  "assets": [
    {{
      "name": "资产中文名",
      "asset_type": "building / road / lamp / billboard / tree / rock / ground 等英文类型",
      "primitive_type": "cube / cylinder / plane / sphere / pyramid",
      "position": [0, 0, 0],
      "rotation": [0, 0, 0],
      "scale": [1, 1, 1],
      "color": "#RRGGBB",
      "tags": ["layout", "prop"],
      "prompt": "用于生成模型和贴图的英文或中文提示词"
    }}
  ]
}}

要求：
1. assets至少8个，最多60个。
2. position、rotation、scale必须是三维数组。
3. palette必须是统一美术风格色板。
4. 不要输出Markdown代码块。
"""

        data = client.chat_json([
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ])

        return self._plan_from_dict(data, request)

    def _plan_from_dict(self, data: Dict[str, Any], request: str) -> ScenePlan:
        style_key, style_cfg = detect_style(str(data.get("style", "")) + " " + request)
        style = str(data.get("style") or style_key)
        scene_type = str(data.get("scene_type") or detect_scene_type(request, style_key))

        raw_palette = data.get("palette")
        if not isinstance(raw_palette, list) or not raw_palette:
            palette = list(style_cfg["palette"])
        else:
            palette = [normalize_hex(str(c), style_cfg["palette"][0]) for c in raw_palette]
            palette = palette[:8] or list(style_cfg["palette"])

        assets: List[AssetSpec] = []
        raw_assets = data.get("assets")

        if not isinstance(raw_assets, list) or not raw_assets:
            raise ValueError("LLM没有生成assets")

        for i, item in enumerate(raw_assets[:60]):
            if not isinstance(item, dict):
                continue

            raw_type = str(item.get("asset_type") or "prop")
            asset_type = safe_filename(raw_type.lower(), f"asset_{i+1}")
            primitive = str(item.get("primitive_type") or infer_primitive(raw_type)).lower()
            primitive = primitive if primitive in ["cube", "cylinder", "plane", "sphere", "pyramid"] else infer_primitive(raw_type)

            asset_id = f"{asset_type}_{i+1:03d}"

            tags = item.get("tags", [])
            if not isinstance(tags, list):
                tags = []

            spec = AssetSpec(
                id=safe_filename(asset_id),
                name=str(item.get("name") or asset_id),
                asset_type=asset_type,
                primitive_type=primitive,
                position=ensure_vec3(item.get("position"), [0, 0, 0]),
                rotation=ensure_vec3(item.get("rotation"), [0, 0, 0]),
                scale=ensure_vec3(item.get("scale"), [1, 1, 1]),
                color=normalize_hex(str(item.get("color") or palette[i % len(palette)]), palette[i % len(palette)]),
                tags=[str(t) for t in tags],
                prompt=str(item.get("prompt") or f"{style} {raw_type}")
            )
            assets.append(spec)

        if not assets:
            raise ValueError("LLM assets为空")

        scene_id = make_scene_id(style, scene_type, request)
        return ScenePlan(
            scene_id=scene_id,
            scene_name=str(data.get("scene_name") or f"{style} {scene_type}"),
            original_request=request,
            style=style,
            scene_type=scene_type,
            palette=palette,
            assets=assets,
            notes="由LLM需求解析Agent生成"
        )

    def _parse_by_rules(self, request: str, seed: int) -> ScenePlan:
        style_key, cfg = detect_style(request)
        scene_type = detect_scene_type(request, style_key)
        palette = list(cfg["palette"])

        rng = random.Random(stable_int(request) ^ seed)
        assets: List[AssetSpec] = []
        counters: Dict[str, int] = {}

        def add(
            asset_type: str,
            primitive_type: str,
            name: str,
            position: List[float],
            scale: List[float],
            color: Optional[str] = None,
            rotation: Optional[List[float]] = None,
            tags: Optional[List[str]] = None,
        ) -> None:
            counters[asset_type] = counters.get(asset_type, 0) + 1
            asset_id = f"{asset_type}_{counters[asset_type]:03d}"
            chosen_color = normalize_hex(color or palette[(len(assets)) % len(palette)])
            spec = AssetSpec(
                id=safe_filename(asset_id),
                name=name,
                asset_type=asset_type,
                primitive_type=primitive_type,
                position=vec3(position),
                rotation=vec3(rotation or [0, 0, 0]),
                scale=vec3(scale),
                color=chosen_color,
                tags=tags or [],
                prompt=f"{cfg['cn']}风格 {name}，{request}"
            )
            assets.append(spec)

        if scene_type == "street":
            self._build_street(request, style_key, palette, rng, add)
        elif scene_type == "garden":
            self._build_garden(request, style_key, palette, rng, add)
        elif scene_type == "castle":
            self._build_castle(request, style_key, palette, rng, add)
        else:
            self._build_default(request, style_key, palette, rng, add)

        scene_id = make_scene_id(style_key, scene_type, request)
        scene_name = f"{cfg['cn']}{SCENE_TYPE_CN.get(scene_type, '场景')}"

        return ScenePlan(
            scene_id=scene_id,
            scene_name=scene_name,
            original_request=request,
            style=style_key,
            scene_type=scene_type,
            palette=palette,
            assets=assets,
            notes="由规则需求解析Agent生成，可替换为LLM解析"
        )

    def _build_street(self, request, style_key, palette, rng, add):
        building_count = parse_count_for_keywords(
            request,
            ["建筑", "大楼", "楼", "房", "building"],
            None
        )
        if building_count is None:
            building_count = 6

        lamp_count = parse_count_for_keywords(
            request,
            ["路灯", "灯", "lamp", "light"],
            None
        )
        if lamp_count is None:
            lamp_count = 8 if style_key == "cyberpunk" or contains_any(request, ["灯", "霓虹", "夜景"]) else 0

        billboard_count = parse_count_for_keywords(
            request,
            ["广告牌", "招牌", "billboard", "sign"],
            None
        )
        if billboard_count is None:
            billboard_count = 4 if style_key == "cyberpunk" or contains_any(request, ["广告", "招牌", "霓虹"]) else 0

        tree_count = parse_count_for_keywords(
            request,
            ["树", "tree"],
            0
        )

        crate_count = parse_count_for_keywords(
            request,
            ["箱子", "crate", "box"],
            0
        )

        add("road", "plane", "主道路", [0, 0, 0], [8, 1, 30], palette[0], tags=["layout", "walkable"])
        add("sidewalk", "plane", "左侧人行道", [-5.2, 0.01, 0], [2.2, 1, 30], palette[1], tags=["layout"])
        add("sidewalk", "plane", "右侧人行道", [5.2, 0.01, 0], [2.2, 1, 30], palette[1], tags=["layout"])

        per_side = max(1, math.ceil(building_count / 2))

        for i in range(building_count):
            side = -1 if i % 2 == 0 else 1
            lane_index = i // 2
            z = spread(lane_index, per_side, 24) + rng.uniform(-0.8, 0.8)
            height = rng.uniform(3.5, 8.5)
            width = rng.uniform(2.0, 3.8)
            depth = rng.uniform(2.4, 4.4)

            add(
                "building",
                "cube",
                f"街边建筑_{i + 1}",
                [side * 7.0, 0, z],
                [width, height, depth],
                palette[(i + 1) % len(palette)],
                tags=["architecture", "blockout"]
            )

        for i in range(lamp_count):
            side = -1 if i % 2 == 0 else 1
            z = spread(i, max(1, lamp_count), 26)
            add(
                "lamp",
                "cylinder",
                f"路灯_{i + 1}",
                [side * 3.2, 0, z],
                [0.18, 3.0, 0.18],
                palette[(i + 2) % len(palette)],
                tags=["prop", "lighting", "emissive"]
            )

        for i in range(billboard_count):
            side = -1 if i % 2 == 0 else 1
            z = spread(i, max(1, billboard_count), 22)
            add(
                "billboard",
                "cube",
                f"霓虹广告牌_{i + 1}",
                [side * 4.3, 2.2, z],
                [2.5, 1.2, 0.15],
                palette[(i + 3) % len(palette)],
                rotation=[0, 90 if side < 0 else -90, 0],
                tags=["prop", "signage", "emissive"]
            )

        for i in range(tree_count):
            side = -1 if i % 2 == 0 else 1
            z = spread(i, max(1, tree_count), 24)
            add(
                "street_tree",
                "cylinder",
                f"街边树_{i + 1}",
                [side * 4.8, 0, z],
                [0.45, 2.4, 0.45],
                palette[(i + 2) % len(palette)],
                tags=["vegetation"]
            )

        for i in range(crate_count):
            add(
                "crate",
                "cube",
                f"街边箱子_{i + 1}",
                [rng.uniform(-2.0, 2.0), 0, rng.uniform(-12, 12)],
                [0.7, 0.7, 0.7],
                palette[(i + 1) % len(palette)],
                tags=["prop", "clutter"]
            )

    def _build_garden(self, request, style_key, palette, rng, add):
        tree_count = parse_count_for_keywords(request, ["树", "tree"], None)
        if tree_count is None:
            tree_count = 10

        rock_count = parse_count_for_keywords(request, ["石头", "岩石", "rock", "stone"], None)
        if rock_count is None:
            rock_count = 5

        lantern_count = parse_count_for_keywords(request, ["灯笼", "灯", "lantern", "lamp"], None)
        if lantern_count is None:
            lantern_count = 4 if style_key == "ancient_chinese" else 0

        has_water = contains_any(request, ["水", "池塘", "湖", "河", "water", "pond", "lake"]) or style_key == "ancient_chinese"
        has_bridge = contains_any(request, ["桥", "bridge"]) or style_key == "ancient_chinese"
        has_pavilion = contains_any(request, ["亭", "亭子", "pavilion"]) or style_key == "ancient_chinese"

        add("ground", "plane", "园林地面", [0, 0, 0], [22, 1, 22], palette[2 % len(palette)], tags=["layout", "ground"])

        if has_water:
            add("water", "plane", "池塘水面", [2.8, 0.02, -2.0], [6.5, 1, 4.2], palette[1 % len(palette)], tags=["layout", "water"])

        if has_bridge:
            add("bridge", "cube", "小桥", [2.8, 0.18, -2.0], [4.5, 0.35, 1.1], palette[3 % len(palette)], tags=["architecture"])

        if has_pavilion:
            add("pavilion_base", "cube", "园林亭台", [-4.0, 0, 3.5], [3.0, 2.2, 3.0], palette[0], tags=["architecture"])
            add("pavilion_roof", "pyramid", "亭台屋顶", [-4.0, 2.1, 3.5], [3.6, 1.1, 3.6], palette[1], tags=["architecture", "roof"])

        for i in range(tree_count):
            angle = rng.random() * math.pi * 2
            radius = math.sqrt(rng.random()) * 9.0
            x = math.cos(angle) * radius
            z = math.sin(angle) * radius

            add(
                "tree_trunk",
                "cylinder",
                f"树干_{i + 1}",
                [x, 0, z],
                [0.35, 2.0, 0.35],
                palette[(i + 3) % len(palette)],
                tags=["vegetation"]
            )
            add(
                "tree_canopy",
                "sphere",
                f"树冠_{i + 1}",
                [x, 1.75, z],
                [1.5, 1.5, 1.5],
                palette[(i + 2) % len(palette)],
                tags=["vegetation"]
            )

        for i in range(rock_count):
            add(
                "rock",
                "pyramid",
                f"景观石_{i + 1}",
                [rng.uniform(-8, 8), 0, rng.uniform(-8, 8)],
                [rng.uniform(0.7, 1.4), rng.uniform(0.4, 1.0), rng.uniform(0.7, 1.4)],
                palette[(i + 4) % len(palette)],
                rotation=[0, rng.uniform(0, 360), 0],
                tags=["prop", "nature"]
            )

        for i in range(lantern_count):
            add(
                "lantern",
                "cylinder",
                f"灯笼_{i + 1}",
                [spread(i, lantern_count, 10), 0, -5.5],
                [0.28, 1.8, 0.28],
                palette[(i + 1) % len(palette)],
                tags=["prop", "lighting", "emissive"]
            )

    def _build_castle(self, request, style_key, palette, rng, add):
        torch_count = parse_count_for_keywords(request, ["火把", "灯", "torch", "lamp"], 4)

        add("floor", "plane", "城堡地面", [0, 0, 0], [18, 1, 18], palette[0], tags=["layout"])
        add("wall", "cube", "北侧城墙", [0, 0, 8], [18, 3, 0.6], palette[1], tags=["architecture"])
        add("wall", "cube", "南侧城墙", [0, 0, -8], [18, 3, 0.6], palette[1], tags=["architecture"])
        add("wall", "cube", "西侧城墙", [-8, 0, 0], [0.6, 3, 18], palette[1], tags=["architecture"])
        add("wall", "cube", "东侧城墙", [8, 0, 0], [0.6, 3, 18], palette[1], tags=["architecture"])

        corners = [(-8, -8), (-8, 8), (8, -8), (8, 8)]
        for i, (x, z) in enumerate(corners):
            add("tower", "cylinder", f"角塔_{i + 1}", [x, 0, z], [1.4, 4.5, 1.4], palette[2], tags=["architecture"])

        add("gate", "cube", "城堡大门", [0, 0, -8.3], [3.0, 2.4, 0.4], palette[3], tags=["architecture", "entrance"])

        for i in range(torch_count):
            side = -1 if i % 2 == 0 else 1
            z = spread(i, torch_count, 10)
            add("torch", "cylinder", f"火把_{i + 1}", [side * 7.6, 1.2, z], [0.18, 1.0, 0.18], palette[4 % len(palette)], tags=["lighting", "emissive"])

    def _build_default(self, request, style_key, palette, rng, add):
        add("ground", "plane", "基础地面", [0, 0, 0], [16, 1, 16], palette[0], tags=["layout"])

        for i in range(4):
            add(
                "block",
                "cube",
                f"体块建筑_{i + 1}",
                [spread(i, 4, 10), 0, rng.uniform(-4, 4)],
                [rng.uniform(1.2, 3.0), rng.uniform(1.5, 4.0), rng.uniform(1.2, 3.0)],
                palette[(i + 1) % len(palette)],
                tags=["blockout"]
            )

        for i in range(4):
            add(
                "prop",
                infer_primitive("prop"),
                f"场景道具_{i + 1}",
                [rng.uniform(-6, 6), 0, rng.uniform(-6, 6)],
                [0.8, 0.8, 0.8],
                palette[(i + 2) % len(palette)],
                tags=["prop"]
            )


# ============================================================
# 资产生成Agent
# ============================================================

class AssetGenerationAgent(Agent):
    name = "资产生成Agent"

    def run(self, ctx: PipelineContext) -> PipelineContext:
        if ctx.plan is None:
            raise RuntimeError("缺少ScenePlan")

        if Image is None or ImageDraw is None:
            raise RuntimeError("缺少Pillow，请先执行：pip install -r requirements.txt")

        scene_dir = ctx.out_dir / ctx.plan.scene_id

        if scene_dir.exists():
            shutil.rmtree(scene_dir)

        mesh_dir = scene_dir / "meshes"
        texture_dir = scene_dir / "textures"
        meta_dir = scene_dir / "meta"

        mesh_dir.mkdir(parents=True, exist_ok=True)
        texture_dir.mkdir(parents=True, exist_ok=True)
        meta_dir.mkdir(parents=True, exist_ok=True)

        ctx.scene_dir = scene_dir
        ctx.generated_assets = []

        ctx.log(self.name, "start", {"scene_dir": scene_dir, "assets": len(ctx.plan.assets)})

        for spec in ctx.plan.assets:
            mesh_path = mesh_dir / f"{spec.id}.obj"
            texture_path = texture_dir / f"{spec.id}.png"

            poly_count = write_primitive_obj(mesh_path, spec.primitive_type)
            generate_texture_png(
                texture_path,
                spec.color,
                ctx.plan.style,
                spec.asset_type,
                stable_int(ctx.plan.scene_id + spec.id)
            )

            generated = GeneratedAsset(
                spec=spec,
                model_path=str(mesh_path.resolve()),
                texture_path=str(texture_path.resolve()),
                poly_count=poly_count,
                status="ok"
            )
            ctx.generated_assets.append(generated)

            save_json(
                {
                    "id": spec.id,
                    "name": spec.name,
                    "asset_type": spec.asset_type,
                    "primitive_type": spec.primitive_type,
                    "poly_count": poly_count,
                    "model_path": str(mesh_path),
                    "texture_path": str(texture_path),
                    "prompt": spec.prompt,
                },
                meta_dir / f"{spec.id}.json"
            )

        save_json(ctx.plan, scene_dir / "scene_plan.json")

        ctx.log(
            self.name,
            "assets_generated",
            {
                "mesh_dir": mesh_dir,
                "texture_dir": texture_dir,
                "generated": len(ctx.generated_assets)
            }
        )

        return ctx


def write_obj(path: Path, vertices: List[Tuple[float, float, float]], faces: List[List[int]]) -> int:
    """
    写OBJ。
    faces使用1-based索引。
    为了让Unity贴图可见，这里给每个顶点自动写一个简单UV。
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("w", encoding="utf-8") as f:
        f.write("# Generated by Multi-Agent Scene Pipeline\n")
        f.write("o generated_asset\n")

        for x, y, z in vertices:
            f.write(f"v {x:.6f} {y:.6f} {z:.6f}\n")

        for x, y, z in vertices:
            u = max(0.0, min(1.0, x + 0.5))
            v = max(0.0, min(1.0, z + 0.5))
            f.write(f"vt {u:.6f} {v:.6f}\n")

        for face in faces:
            f.write("f " + " ".join([f"{idx}/{idx}" for idx in face]) + "\n")

    return len(faces)


def write_cube_obj(path: Path) -> int:
    v = [
        (-0.5, 0.0, -0.5),
        (0.5, 0.0, -0.5),
        (0.5, 1.0, -0.5),
        (-0.5, 1.0, -0.5),
        (-0.5, 0.0, 0.5),
        (0.5, 0.0, 0.5),
        (0.5, 1.0, 0.5),
        (-0.5, 1.0, 0.5),
    ]
    f = [
        [1, 2, 3, 4],
        [5, 8, 7, 6],
        [1, 5, 6, 2],
        [2, 6, 7, 3],
        [3, 7, 8, 4],
        [4, 8, 5, 1],
    ]
    return write_obj(path, v, f)


def write_plane_obj(path: Path) -> int:
    v = [
        (-0.5, 0.0, -0.5),
        (0.5, 0.0, -0.5),
        (0.5, 0.0, 0.5),
        (-0.5, 0.0, 0.5),
    ]
    f = [[1, 2, 3, 4]]
    return write_obj(path, v, f)


def write_cylinder_obj(path: Path, segments: int = 20) -> int:
    vertices: List[Tuple[float, float, float]] = [(0, 0, 0), (0, 1, 0)]
    bottom: List[int] = []
    top: List[int] = []

    for i in range(segments):
        a = 2 * math.pi * i / segments
        vertices.append((0.5 * math.cos(a), 0.0, 0.5 * math.sin(a)))
        bottom.append(len(vertices))

    for i in range(segments):
        a = 2 * math.pi * i / segments
        vertices.append((0.5 * math.cos(a), 1.0, 0.5 * math.sin(a)))
        top.append(len(vertices))

    faces: List[List[int]] = []

    for i in range(segments):
        j = (i + 1) % segments
        faces.append([bottom[i], bottom[j], top[j], top[i]])

    for i in range(segments):
        j = (i + 1) % segments
        faces.append([1, bottom[j], bottom[i]])
        faces.append([2, top[i], top[j]])

    return write_obj(path, vertices, faces)


def write_pyramid_obj(path: Path) -> int:
    v = [
        (-0.5, 0.0, -0.5),
        (0.5, 0.0, -0.5),
        (0.5, 0.0, 0.5),
        (-0.5, 0.0, 0.5),
        (0.0, 1.0, 0.0),
    ]
    f = [
        [1, 2, 3, 4],
        [1, 5, 2],
        [2, 5, 3],
        [3, 5, 4],
        [4, 5, 1],
    ]
    return write_obj(path, v, f)


def write_sphere_obj(path: Path, segments: int = 16, rings: int = 8) -> int:
    vertices: List[Tuple[float, float, float]] = []

    for r in range(rings + 1):
        theta = math.pi * r / rings
        y = 0.5 + 0.5 * math.cos(theta)
        radius = 0.5 * math.sin(theta)

        for s in range(segments):
            phi = 2 * math.pi * s / segments
            x = radius * math.cos(phi)
            z = radius * math.sin(phi)
            vertices.append((x, y, z))

    faces: List[List[int]] = []

    for r in range(rings):
        for s in range(segments):
            a = r * segments + s + 1
            b = r * segments + ((s + 1) % segments) + 1
            c = (r + 1) * segments + ((s + 1) % segments) + 1
            d = (r + 1) * segments + s + 1
            faces.append([a, b, c, d])

    return write_obj(path, vertices, faces)


def write_primitive_obj(path: Path, primitive: str) -> int:
    primitive = primitive.lower()

    if primitive == "plane":
        return write_plane_obj(path)

    if primitive == "cylinder":
        return write_cylinder_obj(path)

    if primitive == "sphere":
        return write_sphere_obj(path)

    if primitive == "pyramid":
        return write_pyramid_obj(path)

    return write_cube_obj(path)


def generate_texture_png(
    path: Path,
    base_color_hex: str,
    style: str,
    asset_type: str,
    seed: int,
    size: int = 256
) -> None:
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow未安装")

    rng = random.Random(seed)
    base = hex_to_rgb(base_color_hex)
    img = Image.new("RGB", (size, size), base)
    draw = ImageDraw.Draw(img)

    # 低成本噪声纹理
    block = 8
    for y in range(0, size, block):
        for x in range(0, size, block):
            delta = rng.randint(-16, 16)
            color = clamp_rgb((base[0] + delta, base[1] + delta, base[2] + delta))
            draw.rectangle([x, y, x + block, y + block], fill=color)

    asset = asset_type.lower()
    style_l = style.lower()
    accent = clamp_rgb((base[0] + 70, base[1] + 70, base[2] + 70))

    if any(k in asset for k in ["building", "wall", "tower", "block"]):
        for yy in range(24, size - 24, 36):
            for xx in range(20, size - 20, 32):
                if rng.random() < 0.7:
                    draw.rectangle([xx, yy, xx + 12, yy + 18], fill=accent)

    elif any(k in asset for k in ["road"]):
        line_color = clamp_rgb((base[0] + 110, base[1] + 110, base[2] + 110))
        for yy in range(0, size, 48):
            draw.rectangle([size // 2 - 4, yy + 8, size // 2 + 4, yy + 28], fill=line_color)

    elif any(k in asset for k in ["water"]):
        for _ in range(18):
            y = rng.randint(10, size - 10)
            draw.arc([10, y - 8, size - 10, y + 8], 0, 180, fill=accent, width=2)

    elif any(k in asset for k in ["billboard", "sign"]):
        draw.rectangle([18, 18, size - 18, size - 18], outline=accent, width=8)
        for i in range(4):
            y = 70 + i * 28
            draw.line([45, y, size - 45, y], fill=accent, width=5)

    elif any(k in asset for k in ["lamp", "light", "lantern", "torch"]):
        for i in range(5):
            x = 40 + i * 42
            draw.line([x, 20, x, size - 20], fill=accent, width=4)

    elif any(k in asset for k in ["tree", "canopy", "vegetation"]):
        for _ in range(60):
            x = rng.randint(0, size)
            y = rng.randint(0, size)
            r = rng.randint(2, 7)
            c = clamp_rgb((base[0] + rng.randint(-20, 30), base[1] + rng.randint(-20, 35), base[2] + rng.randint(-20, 25)))
            draw.ellipse([x - r, y - r, x + r, y + r], fill=c)

    if "cyber" in style_l or "赛博" in style:
        neon_colors = ["#06B6D4", "#F472B6", "#7C3AED", "#FDE047"]
        for _ in range(8):
            c = hex_to_rgb(rng.choice(neon_colors))
            x1 = rng.randint(0, size)
            y1 = rng.randint(0, size)
            x2 = rng.randint(0, size)
            y2 = rng.randint(0, size)
            draw.line([x1, y1, x2, y2], fill=c, width=rng.randint(2, 5))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)


# ============================================================
# 风格校验Agent
# ============================================================

class StyleValidationAgent(Agent):
    name = "风格校验Agent"

    def run(self, ctx: PipelineContext) -> PipelineContext:
        if ctx.plan is None:
            raise RuntimeError("缺少ScenePlan")

        ctx.log(self.name, "start", {"assets": len(ctx.generated_assets)})

        issues: List[Dict[str, Any]] = []
        auto_fixed = 0

        for ga in ctx.generated_assets:
            spec = ga.spec

            if not Path(ga.model_path).exists():
                issues.append({
                    "severity": "error",
                    "asset": spec.id,
                    "message": "模型文件不存在"
                })

            if not Path(ga.texture_path).exists():
                issues.append({
                    "severity": "error",
                    "asset": spec.id,
                    "message": "贴图文件不存在"
                })

            if ga.poly_count > 3000:
                issues.append({
                    "severity": "warning",
                    "asset": spec.id,
                    "message": f"面数过高：{ga.poly_count}"
                })

            if any(v <= 0 for v in spec.scale):
                issues.append({
                    "severity": "error",
                    "asset": spec.id,
                    "message": f"scale非法：{spec.scale}"
                })

            if max(spec.scale) > 80:
                issues.append({
                    "severity": "warning",
                    "asset": spec.id,
                    "message": f"scale过大：{spec.scale}"
                })

            if not re.fullmatch(r"[A-Za-z0-9_\-]+", spec.id):
                issues.append({
                    "severity": "warning",
                    "asset": spec.id,
                    "message": "资产ID包含非规范字符"
                })

            nearest, dist = nearest_palette_hex(spec.color, ctx.plan.palette)

            # 颜色离统一色板过远则自动修复
            if dist > 90:
                old = spec.color
                spec.color = nearest
                generate_texture_png(
                    Path(ga.texture_path),
                    spec.color,
                    ctx.plan.style,
                    spec.asset_type,
                    stable_int(ctx.plan.scene_id + spec.id + "_style_fix")
                )
                auto_fixed += 1
                issues.append({
                    "severity": "auto_fixed",
                    "asset": spec.id,
                    "message": f"颜色不符合统一色板，已从 {old} 修正为 {nearest}"
                })

        error_count = len([i for i in issues if i["severity"] == "error"])
        warning_count = len([i for i in issues if i["severity"] == "warning"])

        score = 100 - error_count * 25 - warning_count * 8 - auto_fixed * 3
        score = max(0, min(100, score))
        passed = error_count == 0 and score >= 80

        report = {
            "passed": passed,
            "score": round(score, 2),
            "issue_count": len(issues),
            "auto_fixed_count": auto_fixed,
            "issues": issues
        }

        ctx.validation_report = report
        ctx.log(self.name, "validation_finished", report)

        return ctx


# ============================================================
# 引擎导入Agent
# ============================================================

class UnityImportAgent(Agent):
    name = "引擎导入Agent"

    def run(self, ctx: PipelineContext) -> PipelineContext:
        if ctx.plan is None or ctx.scene_dir is None:
            raise RuntimeError("缺少ScenePlan或scene_dir")

        ctx.log(self.name, "start", {"unity_project": ctx.unity_project})

        manifest = self._build_manifest(ctx)
        local_manifest = ctx.scene_dir / "manifest.json"
        save_json(manifest, local_manifest)

        # 无论是否提供Unity工程，都在输出目录放一份C#脚本
        unity_script_dir = ctx.scene_dir / "unity"
        unity_script_dir.mkdir(parents=True, exist_ok=True)
        (unity_script_dir / "MultiAgentSceneImporter.cs").write_text(UNITY_EDITOR_SCRIPT, encoding="utf-8")

        if ctx.unity_project:
            self._copy_to_unity_project(ctx, manifest)
        else:
            ctx.manifest_path = local_manifest
            ctx.log(
                self.name,
                "unity_package_prepared",
                {
                    "manifest": local_manifest,
                    "editor_script": unity_script_dir / "MultiAgentSceneImporter.cs",
                    "instruction": "将整个场景目录复制到 Unity: Assets/AI_Generated/<scene_id>/，并将C#脚本复制到 Assets/Editor/"
                }
            )

        return ctx

    def _build_manifest(self, ctx: PipelineContext) -> Dict[str, Any]:
        assert ctx.plan is not None

        unity_root = f"Assets/AI_Generated/{ctx.plan.scene_id}"

        assets = []
        for ga in ctx.generated_assets:
            spec = ga.spec
            model_path = f"{unity_root}/meshes/{Path(ga.model_path).name}"
            texture_path = f"{unity_root}/textures/{Path(ga.texture_path).name}"

            assets.append({
                "id": spec.id,
                "name": spec.name,
                "asset_type": spec.asset_type,
                "primitive_type": spec.primitive_type,
                "model_path": model_path,
                "texture_path": texture_path,
                "source_model_path": ga.model_path,
                "source_texture_path": ga.texture_path,
                "poly_count": ga.poly_count,
                "color": spec.color,
                "position": spec.position,
                "rotation": spec.rotation,
                "scale": spec.scale,
                "tags": spec.tags,
                "prompt": spec.prompt
            })

        validation = {
            "passed": bool(ctx.validation_report.get("passed", False)),
            "score": float(ctx.validation_report.get("score", 0)),
            "issue_count": int(ctx.validation_report.get("issue_count", 0)),
            "auto_fixed_count": int(ctx.validation_report.get("auto_fixed_count", 0)),
            "issues": ctx.validation_report.get("issues", [])
        }

        manifest = {
            "scene_id": ctx.plan.scene_id,
            "scene_name": ctx.plan.scene_name,
            "style": ctx.plan.style,
            "scene_type": ctx.plan.scene_type,
            "original_request": ctx.plan.original_request,
            "palette": ctx.plan.palette,
            "assets": assets,
            "validation": validation,
            "metrics": ctx.metrics,
            "generated_at": now_iso(),
            "pipeline": [
                "RequirementParserAgent",
                "AssetGenerationAgent",
                "StyleValidationAgent",
                "UnityImportAgent"
            ]
        }

        return manifest

    def _copy_to_unity_project(self, ctx: PipelineContext, manifest: Dict[str, Any]) -> None:
        assert ctx.unity_project is not None
        assert ctx.scene_dir is not None
        assert ctx.plan is not None

        project = ctx.unity_project
        assets_dir = project / "Assets"

        if not assets_dir.exists():
            raise RuntimeError(f"不是有效Unity工程，缺少Assets目录：{assets_dir}")

        dest = assets_dir / "AI_Generated" / ctx.plan.scene_id

        if dest.exists():
            shutil.rmtree(dest)

        dest.mkdir(parents=True, exist_ok=True)

        for sub in ["meshes", "textures", "meta"]:
            src = ctx.scene_dir / sub
            if src.exists():
                shutil.copytree(src, dest / sub)

        save_json(manifest, dest / "manifest.json")

        editor_dir = assets_dir / "Editor"
        editor_dir.mkdir(parents=True, exist_ok=True)
        script_path = editor_dir / "MultiAgentSceneImporter.cs"
        script_path.write_text(UNITY_EDITOR_SCRIPT, encoding="utf-8")

        ctx.manifest_path = dest / "manifest.json"

        ctx.log(
            self.name,
            "copied_to_unity_project",
            {
                "unity_assets_dir": dest,
                "manifest": ctx.manifest_path,
                "editor_script": script_path,
                "next_step": "回到Unity，点击 Tools/Multi-Agent Scene/Import From Selected Or Latest Manifest"
            }
        )


# ============================================================
# Pipeline
# ============================================================

class MultiAgentScenePipeline:
    def __init__(
        self,
        use_llm: bool = False,
        unity_project: Optional[Path] = None,
        seed: int = 42
    ):
        self.use_llm = use_llm
        self.unity_project = unity_project
        self.seed = seed

        self.parser = RequirementParserAgent()
        self.generator = AssetGenerationAgent()
        self.validator = StyleValidationAgent()
        self.importer = UnityImportAgent()

    def run(self, request: str, out_dir: Path) -> Dict[str, Any]:
        start = time.time()

        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        ctx = PipelineContext(
            request=request,
            out_dir=out_dir,
            use_llm=self.use_llm,
            unity_project=self.unity_project.resolve() if self.unity_project else None,
            seed=self.seed
        )

        ctx.log("Pipeline", "start", {"request": request, "out_dir": out_dir})

        self.parser.run(ctx)
        self.generator.run(ctx)
        self.validator.run(ctx)

        elapsed_before_import = time.time() - start
        ctx.metrics = estimate_metrics(len(ctx.generated_assets), elapsed_before_import)

        self.importer.run(ctx)

        elapsed_total = time.time() - start
        ctx.metrics["elapsed_seconds"] = round(elapsed_total, 2)

        # 写日志
        if ctx.scene_dir:
            log_path = ctx.scene_dir / "pipeline_log.jsonl"
            with log_path.open("w", encoding="utf-8") as f:
                for line in ctx.logs:
                    f.write(json.dumps(make_jsonable(line), ensure_ascii=False) + "\n")

            if ctx.unity_project and ctx.manifest_path:
                try:
                    shutil.copy2(log_path, ctx.manifest_path.parent / "pipeline_log.jsonl")
                except Exception:
                    pass

        summary = {
            "scene_id": ctx.plan.scene_id if ctx.plan else "",
            "scene_name": ctx.plan.scene_name if ctx.plan else "",
            "style": ctx.plan.style if ctx.plan else "",
            "scene_type": ctx.plan.scene_type if ctx.plan else "",
            "asset_count": len(ctx.generated_assets),
            "validation": ctx.validation_report,
            "metrics": ctx.metrics,
            "scene_dir": str(ctx.scene_dir) if ctx.scene_dir else "",
            "manifest_path": str(ctx.manifest_path) if ctx.manifest_path else "",
            "unity_next_step": "Unity菜单：Tools/Multi-Agent Scene/Import From Selected Or Latest Manifest"
        }

        ctx.log("Pipeline", "finished", summary)
        return summary


def estimate_metrics(asset_count: int, elapsed_seconds: float) -> Dict[str, Any]:
    """
    粗略估算效率：
    手工地编：前期沟通30分钟 + 每个资产12分钟
    AI流水线：人工检查5分钟 + 每个资产0.8分钟 + 实际运行耗时
    """
    manual_minutes = 30 + asset_count * 12
    ai_minutes = 5 + asset_count * 0.8 + elapsed_seconds / 60.0
    gain = (1.0 - ai_minutes / manual_minutes) * 100 if manual_minutes > 0 else 0

    return {
        "asset_count": asset_count,
        "manual_minutes_estimated": round(manual_minutes, 2),
        "ai_minutes_estimated": round(ai_minutes, 2),
        "efficiency_gain_percent": round(max(0, min(99, gain)), 2),
        "elapsed_seconds": round(elapsed_seconds, 2)
    }


# ============================================================
# CLI
# ============================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="多Agent协同游戏场景制作自动化系统")

    parser.add_argument(
        "--request",
        "-r",
        type=str,
        default="赛博朋克街道，有6栋建筑、8盏路灯、4块霓虹广告牌",
        help="自然语言场景需求"
    )

    parser.add_argument(
        "--out",
        type=str,
        default="./output",
        help="输出目录"
    )

    parser.add_argument(
        "--unity-project",
        type=str,
        default="",
        help="Unity工程根目录，例如 D:/UnityProjects/MyGame。可不填。"
    )

    parser.add_argument(
        "--use-llm",
        action="store_true",
        help="启用OpenAI兼容接口进行需求解析"
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="随机种子"
    )

    args = parser.parse_args()

    unity_project = Path(args.unity_project) if args.unity_project else None

    pipeline = MultiAgentScenePipeline(
        use_llm=args.use_llm,
        unity_project=unity_project,
        seed=args.seed
    )

    summary = pipeline.run(
        request=args.request,
        out_dir=Path(args.out)
    )

    print("\n========== Pipeline Summary ==========")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("======================================\n")


if __name__ == "__main__":
    main()
