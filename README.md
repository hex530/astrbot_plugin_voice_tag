# 语音标签（astrbot_plugin_voice_tag）

作者：**夕小柠**

让模型在回复正文里写【语音：xxx】，标记内那一小段就会自动转成语音发出去，
标记外的文字照常发——位置完全由标记所在位置决定，模型不需要调用任何工具，
并与 AstrBot 自带的分段回复兼容。

## 效果示例

模型输出：

```
宝宝我爱你【语音：宝宝】
```

客户端收到：先一条文字“宝宝我爱你”，紧接着一条语音念“宝宝”。

## 工作原理

本插件分两步：

1. `on_llm_request`——往 System Prompt 末尾注入一段标签使用说明，告诉模型可以用 `【语音：】`。
2. `on_decorating_result`——在“结果装饰”这一层把整条回复按标签切开：
   - 标记外 -> `Plain` 文字组件
   - 标记内 -> 先清洗（可选翻译）-> 调当前 TTS Provider 出音频 -> `Record` 语音组件

因为切分发生在平台分段之前，标签与每段文字/语音一一对应，互不打架。

## 功能一览

| 功能 | 说明 | 默认 |
|------|------|------|
| 语音标签 | 【语音：xxx】处转语音，位置随标记 | 开 |
| 文本清洗 | 颜文字、特殊符号、网路词、重复字、标点折叠 | 开 |
| 双语 TTS | 文字中文、语音朗读外语（需配翻译API） | 关 |
| 停顿标记 | 为 MiniMax TTS 加 `<#x#>` 停顿 | 关 |
| speak 工具 | 模型主动发语音的工具（可选） | 关 |

## 配置说明

- `enable`：总开关。
- `voice_tag_prompt`：注入给模型的标签说明，可自行改写，但标签形状须保留 `【语音：】`。
- `tag_pattern`：标签正则，默认匹配 `【语音：xxx】`（中英文冒号都认）。
- `max_length`：单条语音最大字数，超过则跳过转语音、只发文字。
- `bilingual_tts` / `tts_language` / `translate_api_*`：双语朗读相关。
- `tts_pause_markers`：MiniMax 停顿标记。
- `enable_speak_tool`：是否开放 `speak` 工具（默认关）。
- `remove_patterns` / `filter_words` / `replacement_words` / `max_repeat_count`：清洗规则。

## 命令

| 命令 | 说明 |
|------|------|
| `/voice_test <文字>` | 测试清洗与切分效果 |
| `/voice_status` | 查看插件当前状态 |

## 安装

把本文件夹放进 AstrBot 的 `data/plugins/` 下，重启 AstrBot 即可。

## 与旧插件的取舍

本插件自带清洗与双语，**不再包装 TTS Provider**。因此若同时开启旧的
`tts_sanitizer_bilingual`，会出现双重清洗、双重翻译。请**停用旧插件**，只留本插件。

## 致谢

机制参考了社区插件 `astrbot_plugin_tts_modify`（作者 L1ke40oz）的“结果装饰层按标签切分”思路，
以及 `astrbot_plugin_tts_sanitizer_bilingual`（作者柠弥，基于柯尔的原版扩展）的清洗与双语实现思路。
本插件为独立重写，未直接复用其代码。

## 作者与反馈

- 作者：夕小柠
- QQ：3678238280
- 插件群：720440381
