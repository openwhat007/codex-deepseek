# codex-deepseek

让 OpenAI Codex CLI 直接使用 DeepSeek API。

## 为什么需要这个？

Codex CLI（v0.128.0+）只支持 OpenAI Responses API（`POST /responses`），DeepSeek 只提供 `/chat/completions` 端点。本工具在本地做协议转换，一行命令搞定。

```
Codex CLI ──/responses──▶ codex-deepseek (localhost:9099) ──/chat/completions──▶ DeepSeek API
```

## 快速开始

### 1. 启动代理

无需预装依赖，首次运行自动安装。

```bash
# 方式一：命令行传 API key
python proxy.py --api-key sk-your-deepseek-key

# 方式二：环境变量
export DEEPSEEK_API_KEY=sk-your-deepseek-key
python proxy.py

# 后台运行
nohup python proxy.py --api-key sk-xxx > proxy.log 2>&1 &
```

### 2. 配置 Codex

编辑 `~/.codex/config.toml`：

```toml
model_provider = "deepseek"
model = "deepseek-v4-pro"
model_context_window = 1000000

[model_providers.deepseek]
name = "DeepSeek"
base_url = "http://127.0.0.1:9099"
```

### 3. 使用 Codex

```bash
codex          # 交互模式
codex exec "your prompt"  # 非交互模式
```

## 命令行参数

| 参数 | 环境变量 | 默认值 | 说明 |
|------|----------|--------|------|
| `--port` | `PORT` | `9099` | 代理监听端口 |
| `--upstream` | `UPSTREAM_URL` | `https://api.deepseek.com/chat/completions` | 上游 API 地址 |
| `--api-key` | `DEEPSEEK_API_KEY` 或 `OPENAI_API_KEY` | _(从请求头透传)_ | 注入到上游请求的 API key |

## 适配其他模型服务

```bash
# Ollama
python proxy.py --upstream http://localhost:11434/v1/chat/completions

# LM Studio
python proxy.py --upstream http://localhost:1234/v1/chat/completions

# 任何 OpenAI 兼容 API
python proxy.py --upstream https://your-api.com/v1/chat/completions --api-key sk-xxx
```

## 代理做了什么

### 兼容性处理

| 问题 | 原因 | 处理 |
|------|------|------|
| `developer` role | DeepSeek 只认 system/user/assistant/tool | 映射为 `system` |
| `web_search` 等工具类型 | DeepSeek 只支持 `type: "function"` | 过滤掉 |
| 工具定义格式 | Responses API 扁平格式 vs Chat Completions 嵌套 `function` | 自动转换 |
| `reasoning_content` | DeepSeek 思考模式要求多轮对话传回此字段 | 自动补空值 |
| SSE 事件格式 | Codex 期望 Responses API 事件序列 | 完整转换 |

### 请求转换

| Responses API | Chat Completions |
|---|---|
| `instructions` | `messages[0]` = `{role: "system", ...}` |
| `input` (string) | `messages[-1]` = `{role: "user", ...}` |
| `input` (array) | 逐项转成 messages |
| `input[].type = "function_call"` | `{role: "assistant", tool_calls: [...]}` |
| `input[].type = "function_call_output"` | `{role: "tool", tool_call_id: ...}` |
| `max_output_tokens` | `max_tokens` |

### 响应转换（SSE）

Chat Completions 的流式 chunk 转成 Responses API 事件序列：

```
response.created
response.output_item.added
response.content_part.added
response.output_text.delta        ← 每个 token
response.output_text.done
response.content_part.done
response.output_item.done
response.completed
```

工具调用额外产生：

```
response.output_item.added        ← function_call
response.function_call_arguments.delta
response.function_call_arguments.done
response.output_item.done
```

## 已知限制

- 代理需要单独启动，Codex 不会自动管理
- Codex 内置的 `web_search` 等工具被过滤，DeepSeek 无法使用
- Codex 会提示 "Model metadata not found" 警告，不影响使用

## 排查

代理错误日志输出到 stderr。如果 Codex 报 "stream disconnected"，检查代理日志：

```bash
python proxy.py --api-key sk-xxx 2>proxy_err.log
cat proxy_err.log
```

常见错误：
- `upstream 400: unknown variant "developer"` → role 映射问题（已内置处理）
- `upstream 400: missing field "function"` → 工具格式问题（已内置处理）
- `upstream 400: reasoning_content must be passed back` → 思考模式字段缺失（已内置处理）
