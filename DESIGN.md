# MaiBot 奶龙 / 奶蛙随叫随到表情包助手设计

## 目标与交付边界

用户只需说“来个奶龙”或“奶蛙 开心”，麦麦也能在合适的会话主动选图。每次请求最多尝试 3 个不同候选，取到可用图片后只走一次发送链路。采用**云端索引缓存 + 按需单张拉取**，不克隆、不打包、不预热约 2 GB 的整库素材。

阶段 3 已将 Command、Tool 和管理页接入同一抽图管道。启动与状态查询只读取本地索引和目录，首次抽图、过期刷新或手动刷新才访问云端。

## 分层与目录

| 落点 | 职责 |
|---|---|
| `_manifest.json`、`requirements.txt` | 身份、版本、发送能力与依赖 |
| `config.py` | 六个中文分区、约束、归一化和界面元数据 |
| `plugin.py` | 工厂、生命周期、Command / Tool / 私有 API，获取可信会话 |
| `nailong_core/__init__.py` | 核心包入口；同目录的 models、network、index_store、image_cache、converter、selector、rate_limit 分别提供模型、网络、索引、缓存、转换、筛选和限流 |
| `webui.json`、`webui/index.html` | 侧栏自定义页、桥接绑定与内联确认 |
| `tests/test_smoke.py` | 清单、配置、隔离加载、注册、热更与页面绑定 |
| `README.md`、`LICENSE`、`.gitignore` | 使用说明、代码许可、本机配置与构建产物排除 |

入口校验会话和权限 → 按会话、群、用户加锁检查冷却 → 加载索引并合并本地候选 → 筛关键词、格式和近期记录 → 读取单张并验证 → 可选转换 → 发送 → 成功记账。预览复用取图流程，不发送、不消耗聊天冷却和去重额度。

## 双源索引与本地追加

统一记录角色、来源、稳定标识、相对路径、格式、字节数、版本指纹和检索词。只接受正常相对文件路径，拒绝绝对路径、网址、反斜杠、空段和父目录跳转。允许 GIF、PNG、JPEG（jpg/jpeg）、WebP 和 BMP，扩展名不区分大小写；大小需为正整数，`max_bytes = max_file_size_mb * 1024 * 1024`，默认 5 MB，等于上限可用。

### 奶龙：GeorgeNaNN/nailong-memes（main）

请求 GitHub Trees API：`https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1`。读取 `tree` 中 `type == "blob"` 的普通文件，限定 `gif/`、`images/` 下合法图片，排除链接与非图片。按 `size` 预筛，仓库中存在 6–12 MB GIF，不能等下载后才丢弃。保留 `path`、`sha`、大小和文件名检索词，不保存原始响应。响应标记 `truncated` 时不以残缺目录覆盖可用索引。

### 奶蛙：fisher-byte/NaiwaHub（main）

通过 `https://raw.githubusercontent.com/{repo}/{branch}/metadata.json` 读取 `assets` 数组。使用原始字段名：

| 字段 | 处理 |
|---|---|
| `stableID`、`file`、`type`、`format`、`bytes` | 身份、原图路径、类别、格式和大小 |
| `title.{zh,en}`、`description.{zh,en}` | 标题和描述检索，缺失语言按空处理 |
| `mood.{id,zh,en}`、`tags.{zh,en}` | 情绪标识、双语心情和标签数组 |
| `series.{id,label.{zh,en}}` | 系列标识和中英文标签 |
| `restoredCopy.{file,format,bytes}` | 作为独立的修复版候选校验 |

1. 先排除 `type == "video"`、非图片格式、扩展名与格式冲突、`.mp4` 或 `.webm`；即使有图片修复版也不能把视频转为候选。
2. `prefer_restored=True` 时，仅在 `restoredCopy` 存在且路径、格式合规、`0 < restoredCopy.bytes <= max_bytes` 时选择 `restoredCopy.file`。大小与格式也取修复版，不提前因原图超限丢弃合规修复版。
3. 否则回退 `file` 并独立校验原图 `0 < bytes <= max_bytes`，不合规则跳过。缺失大小不能当成零。两版共用 `stableID` 去重，但下载缓存键区分版本和路径。

### 持久化与本地图库

每源独立精简 JSON 索引，包含格式版本、来源配置指纹、抓取时间和记录。仓库、分支、大小、修复版偏好变化即失效。有效期 `index_ttl_hours` 默认 24 小时；按需刷新，同源在途合并。限制索引响应大小，校验结构后写同目录临时文件并原子替换。刷新失败保留同指纹旧索引并标注过期；首次失败则只用本地。关闭源后不使用其旧索引。

`local_nailong_dir` 和 `local_naiwa_dir` 留空分别扫描数据目录下的 `local/nailong`、`local/naiwa`。用户自放图片按角色追加，不复制进下载缓存；文件名参与搜索。解析真实路径并限制在指定根目录内，不跟随外部链接。读取前后检查体积和内容，文件消失则跳过。云端不可用可回落同角色本地候选；清缓存不可删除本地原件。

## 网络和磁盘预算

- 按仓库、分支、文件路径分段编码拼接 raw 地址。配置 `github_proxy_prefix` 时先尝试前缀加完整原始网址；Trees API 仅在 `proxy_for_api` 开启时才尝试。raw 与 API 的失败和直连回退各自独立，不用一个探测结果代替另一条链路。
- 加速失败或返回伪装成图片的网页时，去掉前缀回退原站一次。独立的 `http_proxy` 仍生效，不绕过用户网络策略。使用 httpx 异步请求，限制单次 `request_timeout_seconds` 和总尝试次数；尊重限流等待，不循环重试。日志不输出代理凭据、原始响应和本地路径。
- 下载流先查 Content-Length，缺失时仍按实际解码块累计，超过上限立即中断并清理临时文件。核对 GIF87a/GIF89a、PNG 签名、JPEG 起始字节或 RIFF/WEBP 魔数，再用 Pillow 验证格式、尺寸和解码安全，拒绝损坏、伪装或解压炸弹。缓存命中也按当前限制检查。
- 本地磁盘 LRU 用来源、版本指纹和路径组成键，命中更新最近访问时间；相同键合并下载。检查 `cache_max_entries`（200 张）与 `cache_max_mb`（256 MB），任一超限按最久未使用顺序淘汰到两者均合规。单张超过总预算则不缓存。只管理自己的下载目录，重启时修复缺失记录、回收残留临时文件。

## 双入口与治理

**Command**：默认 `/` 可选，`require_prefix` 开启后必须带配置前缀。注册时转义前缀和别名并做整条匹配。奶龙、来个奶龙、来只奶龙、龙来；奶蛙、来个奶蛙、来只奶蛙、蛙来；随机表情、来个随机表情。空格后允许最多 80 字关键词，如 `奶蛙 开心`。`奶龙状态`、`奶蛙状态` 不下载图片。修改注册模式后重载插件以刷新宿主路由。

**Tool**：`send_nailong_or_naiwa_meme(character="random", keyword_or_mood="")`。麦麦可主动或被点名时调用，默认关闭；角色限定 `random/nailong/naiwa`。只把这两个参数暴露给模型。按参考插件从宿主注入的 `kwargs["stream_id"]`、`kwargs["chat_id"]`、`message["session_id"]` 依次取首个有效值，缺失报 `NO_SESSION`。命令首选 Runner 的 `stream_id`，否则取消息会话。不得从关键词或模型参数指定目标群。

两入口共用总开关、群号和用户上下文。`off` 不限制，`whitelist` 仅允许名单内群，`blacklist` 排除名单内群；明确为群聊却缺少群号时限制模式拒绝。私聊不受群名单限制。用单调时钟在同一临界区检查群级、用户级冷却（默认 5 秒、10 秒，零关闭），并发请求不可同时通过；发送成功才写入时间戳，`notify_on_cooldown` 默认静默。状态查询与管理预览不占用冷却。

按角色合并候选，再匹配归一化文件名、标题、描述、情绪、标签和系列。未命中且 `fallback_random_on_miss` 开启才去掉关键词，不放宽角色或格式。按会话维护最近 `dedup_window_size` 张成功图片的稳定标识，零关闭；候选耗尽时从最旧记录逐个放宽，发送失败不入窗。

## QQ 发送与生命周期

1. `only_gif` 优先：仅接收经解码确认的多帧 GIF，不以静态转码冒充动图。原生 GIF 直接保留，不重新编码。
2. 启用 `convert_static_to_gif` 时，仅对非 GIF 静态图用 Pillow 在内存转单帧 GIF。先转 RGBA，按 `static_gif_max_side` 等比缩小，保留透明遮罩，量化时预留透明索引并处理半透明边缘，写入 BytesIO。转换失败或结果超限使用已验证原图，不写回原件。
3. 默认 `await ctx.send.emoji(emoji_data, stream_id)`，参数为纯 base64，不带数据网址前缀。返回 False 或抛异常且 `fallback_to_image` 开启才调用一次 `await ctx.send.image(image_data, stream_id)`；不因发送失败重新抽图。图片模式直接走后者。文字提示使用 `ctx.send.text(text, stream_id)`，无需表情库读取权限。
4. Runner 注入配置后通知 `on_config_update`；仅自身范围递增 `config_generation`。卸载置停止态并使旧代次失效。异步任务捕获代次，恢复后及写缓存、发送前复核；已发出的请求无法撤回，不把旧结果写入新状态。重载和卸载停用旧服务，关闭 HTTP 客户端并隔离索引和缓存写入。

## 管理页与兼容性

`webui.json` 使用 v2 `custom` 和 `structured_arguments`，避免 1.4.8–1.5.x 声明式节点差异。等待 `window.maibot.ready` 后调用 query/action，不直接访问宿主内部接口。桥接最多并发 2 个，本页串行；iframe 内不用原生 alert/confirm，清缓存用页内二次确认。所有 API 均为 `public=False`。

| 绑定 | 私有 API | 目标 |
|---|---|---|
| query: get_status | get_status | 加载、开关、配置代次、索引时间与容量 |
| action: refresh_index | refresh_index | 分源手动刷新并报告各自结果 |
| action: test_draw | test_draw | 按角色和心情测试抽图，返回最长边 420 像素、编码前不超过 36 KiB 的 PNG 首帧缩略图，不发消息 |
| action: check_connectivity | check_connectivity | 分别检测 raw、API 加速与直连，不接受任意目标地址 |
| action: clear_cache | clear_cache | 仅清理下载缓存，返回释放量 |

| Host 声明范围 | SDK 2.23.0–2.23.x | SDK 2.24.0–2.24.x |
|---|---|---|
| 1.4.8–1.4.99 | 目标兼容 | 目标兼容 |
| 1.5.0–1.5.99 | 目标兼容 | 目标兼容 |

清单上界分别为 1.5.99 和 2.24.99。版本校验不等于每个组合均实机运行。验收先跑离线冒烟，再用真实 Host 的 ManifestValidator、PluginLoader 和 webui_schema 检查注册；真实 QQ 显示效果、外网可用性和宿主 iframe 联调须单独验证。
