# Markdown + 图片同步到 Notion

**注意：！！！脚本由Codex生成**

该脚本用于把 `webpage-chinese-markdown` skill 生成的 Markdown 目录同步到 Notion：

```text
文章目录/
├── 文章.md
└── images/
    ├── figure_01.png
    └── ...
```

正文通过 Notion Markdown Content API 写入；本地图片通过 File Upload API 上传到 Notion 托管存储，并按照 Markdown 中的原始位置插入。

## 功能

- 支持 YAML 和 JSON 配置文件；
- 配置文件中可保存 Token、父页面、Markdown 路径等；
- 首次同步自动创建 Notion 子页面；
- 后续同步自动更新同一页面；
- 上传 Markdown 中的本地图片；
- 支持导入远程 HTTPS 图片或保留外链；
- 支持 Dry Run，在上传前检查 Markdown 和图片路径；
- 支持网络错误、限流和服务端错误自动重试。

配置覆盖优先级：

```text
命令行参数 > 环境变量 > YAML/JSON 配置 > 默认值
```

## 1. 准备 Notion Connection

1. 打开 Notion Developer Portal，创建 Internal Connection 或 Personal Access Token。
2. 开启页面创建、内容插入、内容更新和属性写入所需权限。
3. 打开作为父级的 Notion 页面。
4. 点击页面右上角菜单，选择 **Add connections**，添加刚创建的 Connection。
5. 复制该父页面的 URL 或页面 ID。

## 2. 安装依赖

```bash
cd notion_markdown_sync
python -m venv .venv
```

Linux / macOS：

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

Windows PowerShell：

```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

依赖包括：

```text
requests
PyYAML
```

## 3. 使用 YAML 配置

复制示例：

```powershell
Copy-Item config.example.yaml config.local.yaml
```

编辑 `config.local.yaml`：

```yaml
notion:
  token: "ntn_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
  parent_page_id: "https://www.notion.so/xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
  page_id: null
  api_version: "2026-03-11"

document:
  # 相对路径以配置文件所在目录为基准。
  markdown: "../The_Transformers/The_Transformers.md"
  # null 表示从 Markdown 首个一级标题提取页面标题。
  title: null

sync:
  # null 表示在 Markdown 旁生成状态文件。
  state_file: null
  new_page: false
  no_state: false
  external_image_mode: "import"
  allow_delete_child_content: false
  dry_run: false
  max_retries: 6
```

只检查，不上传：

```powershell
python sync_md2notion.py --config config.local.yaml --dry-run
```

正式同步：

```powershell
python sync_md2notion.py --config config.local.yaml
```

## 4. 使用 JSON 配置

复制示例：

```powershell
Copy-Item config.example.json config.local.json
```

编辑 `config.local.json`：

```json
{
  "notion": {
    "token": "ntn_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "parent_page_id": "https://www.notion.so/xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "page_id": null,
    "api_version": "2026-03-11"
  },
  "document": {
    "markdown": "../The_Transformers/The_Transformers.md",
    "title": null
  },
  "sync": {
    "state_file": null,
    "new_page": false,
    "no_state": false,
    "external_image_mode": "import",
    "allow_delete_child_content": false,
    "dry_run": false,
    "max_retries": 6
  }
}
```

运行：

```powershell
python sync_md2notion.py --config config.local.json
```

## 5. 不把 Markdown 路径写进配置

也可以保留位置参数：

```powershell
python sync_md2notion.py `
  "D:\The_Transformers\The_Transformers.md" `
  --config "D:\notion_markdown_sync\config.local.yaml"
```

命令行中的 Markdown 路径会覆盖配置中的 `document.markdown`。

## 6. 首次同步与后续更新

首次成功后，默认在 Markdown 旁生成状态文件：

```text
The_Transformers.md.notion-sync.json
```

其中保存创建出的 Notion `page_id`。以后再次运行同一命令时，会更新同一页面，而不是重复创建。

强制创建新页面：

```powershell
python sync_md2notion.py --config config.local.yaml --new-page
```

直接覆盖已有页面：

```powershell
python sync_md2notion.py `
  --config config.local.yaml `
  --page-id "https://www.notion.so/已有页面地址"
```

## 7. 配置项说明

### `notion`

| 配置项 | 作用 |
|---|---|
| `token` | Notion Token |
| `parent_page_id` | 首次创建页面时使用的父页面 URL 或 ID |
| `page_id` | 直接覆盖已有页面；设置后不创建新子页面 |
| `api_version` | Notion API 版本，默认 `2026-03-11` |

### `document`

| 配置项 | 作用 |
|---|---|
| `markdown` | Markdown 文件路径；相对路径基于配置文件目录 |
| `title` | 页面标题；为 `null` 时提取 Markdown 首个 H1 |

### `sync`

| 配置项 | 作用 |
|---|---|
| `state_file` | 状态文件路径；`null` 时放在 Markdown 旁 |
| `new_page` | 忽略状态文件，重新创建页面 |
| `no_state` | 不读取也不写入状态文件 |
| `external_image_mode` | `import` 导入远程图片；`link` 保留外链 |
| `allow_delete_child_content` | 覆盖时是否允许删除目标页中的子页面或子数据库 |
| `dry_run` | 只检查，不调用 Notion API |
| `max_retries` | 限流或服务错误时的最大重试次数，范围 0–20 |

## 8. 环境变量仍然可用

脚本也支持：

```text
NOTION_TOKEN
NOTION_API_KEY
NOTION_PARENT_PAGE_ID
NOTION_PAGE_ID
NOTION_API_VERSION
NOTION_MARKDOWN_FILE
NOTION_PAGE_TITLE
NOTION_EXTERNAL_IMAGE_MODE
NOTION_NEW_PAGE
NOTION_NO_STATE
NOTION_ALLOW_DELETE_CHILD_CONTENT
NOTION_DRY_RUN
```

例如配置中保存父页面，但 Token 仍使用环境变量：

```powershell
$env:NOTION_TOKEN="ntn_xxx"
python sync_md2notion.py --config config.local.yaml
```

## 9. 图片识别规则

脚本会转换独占一行的标准 Markdown 图片：

```markdown
![替代文本](images/example.png)

*图 1：图片说明*
```

紧随图片后的斜体行会作为 Notion 图片 Caption。图片会按 Markdown 中出现的顺序插入。

本地图片处理流程：

```text
创建 File Upload
→ 上传文件
→ 创建 file_upload 图片块
→ 插入原始位置
```

小于等于 20 MiB 的文件使用单次上传；更大的文件使用多分片上传。实际文件大小仍受 Notion 工作区上传额度限制。

## 10. 常用命令行参数

```text
--config PATH
--parent-page-id PAGE
--page-id PAGE
--title TITLE
--token TOKEN
--api-version VERSION
--state-file PATH
--new-page / --reuse-page
--no-state / --use-state
--external-image-mode import|link
--allow-delete-child-content / --protect-child-content
--dry-run / --execute
--max-retries NUMBER
```

查看完整帮助：

```powershell
python sync_md2notion.py --help
```

## 11. 安全说明

配置文件中可能包含 Notion Token。请使用 `config.local.yaml` 或 `config.local.json` 存放真实配置，并确保 `.gitignore` 包含：

```gitignore
config.local.yaml
config.local.yml
config.local.json
*.notion-sync.json
```

不要把真实 Token 上传到 GitHub、网盘或聊天群。

覆盖同步默认不会删除页面中的子页面或子数据库。如果目标页面完全由脚本管理，并且确实需要覆盖这些内容，才启用：

```yaml
sync:
  allow_delete_child_content: true
```
