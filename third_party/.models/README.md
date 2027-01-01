# 本地模型

这些模型都是**纯 CPU（onnxruntime）**，不占显存，也不需要联网。代码里都做了懒加载 +
失败降级：文件缺了不会崩，只会让对应那一步跳过，并在面板/日志里写明原因。

## 随仓库自带（开箱即用）

| 文件 | 用途 | 大小 | 许可 |
|---|---|---|---|
| `nanodet-plus-m_416.onnx` | 人体检测（单类 person，判断「图里有没有人」） | 4.8 MB | Apache-2.0 |
| `nudenet-320n.onnx` | 真人裸露检测（18 类部位框，`organ_real_model` 默认） | 12.1 MB | Apache-2.0 |
| `censor_detect_v1.0_n.onnx` | 二次元裸露检测（3 类，`organ_anime_model` 默认） | 12.1 MB | MIT |

## 可选大模型（不进仓库，按需下载）

`python tools/fetch_organ_models.py --list` 查看全部，`--only <名字>` 下载（默认走 hf-mirror）：

| 名字 | 文件 | 说明 | 许可 |
|---|---|---|---|
| `nudenet640` | `nudenet-640m.onnx` | 真人更准（约 100 MB，超过 GitHub 单文件限制所以不随仓库） | MIT |
| `anime_censor_s` | `censor_detect_v1.0_s.onnx` | 二次元更准（约 43 MB） | MIT |
| `hotscreen_real` | `hs-real-y11n-640-fp32.onnx` | 真人第二意见（YOLO11n，16 类） | 模型页未声明，自行核对 |
| `hotscreen_anime` | `hs-real-anime-y11n-640-fp32.onnx` | 二次元第二意见（YOLO11n，16 类） | 模型页未声明，自行核对 |

## 来源

官方 release 都在 GitHub，国内直连拉不动（实测 502 / 超时）。这里用的是 hf-mirror
上的转版，权重是同一份，只是换了托管：

- 人体检测：`nouman/nanodet-plus-onnx` → `plus-m-416/nanodet-plus-m_416.onnx`
- 裸露检测：`deepghs/nudenet_onnx` → `nudenet-320n.onnx`
- 二次元检测：`deepghs/anime_censor_detection` → `censor_detect_v1.0_n/model.onnx`

完整第三方来源、许可与按需下载模型清单见仓库根目录 `第三方声明.md`。

## 换模型

模型路径都能在 `config.yaml` 里改，留空就用这里的默认文件：

```yaml
vision_triage:
  person_model: ""     # 换人体检测
  organ_real_model: nudenet320   # 真人轨换模型（nudenet320 / nudenet640 / hotscreen_real）
  organ_anime_model: anime_censor_n  # 二次元轨换模型（anime_censor_n / anime_censor_s / hotscreen_anime）
```

## 注意

- **通道顺序错了不会报错，只会让分数整体塌掉。** 裸露检测按 BGR / 255 训练，改动
  预处理时要拿已知图片对一遍分数，别只看跑不跑得起来。
- **类别顺序必须和模型输出通道一一对应**（见 `sc_organ.py` 的 `MODELS[...]["classes"]`），
  错一位就会把「脚」当成别的部位。
- **`ok=False` 是「不知道」，不是「干净」。** 调用方一律不能把加载失败当成放行，
  否则模型哪天丢了，该拦的图会当普通图投出去。
