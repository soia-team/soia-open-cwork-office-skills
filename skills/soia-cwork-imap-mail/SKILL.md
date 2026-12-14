---
name: soia-cwork-imap-mail
description: 通过标准 IMAP4-SSL 严格只读检索企业邮箱与个人邮箱历史邮件，支持中文文件夹解码、按发件人/日期/中文关键词过滤及正文摘录。触发：「查企业邮箱」「搜索历史邮件」「IMAP 搜邮件」「检索调薪/历史邮件」
version: 1.0.0
created_at: 2026-12-14 11:36:33
updated_at: 2026-12-14 11:36:33
created_by: gemini-3.1-pro
updated_by: gemini-3.1-pro
---

# soia-cwork-imap-mail

通过标准 `IMAP4-SSL` 协议对企业邮箱或个人邮箱执行**严格只读**的文件夹盘点与历史邮件检索。全程强制 `imap.select(folder, readonly=True)` 与 `BODY.PEEK[]` 拉取，不标记已读、不移动、不删除、不修改、不发信；凭据仅从环境变量或 macOS Keychain 读取，绝不写入配置文件或回显到终端日志。

## 客户可读说明

### 这个技能可以做什么

| 客户想要 | 技能会做 | 客户能看到 |
|---|---|---|
| 盘点邮箱全部文件夹 | 调用 `IMAP LIST` 并自动解码 Modified UTF-7 中文文件夹名与可选标记 | 文件夹清单（解码名、原始编码名、是否可选） |
| 按条件检索历史邮件 | 结合服务端日期粗筛与客户端 UTF-8 过滤（发件人、主题、正文中文关键词、日期范围），支持单文件夹或全邮箱搜索 | 结构化 JSON 或 Markdown 邮件清单（含时间、发件人、主题、Message-ID） |
| 抽取关键邮件正文摘要 | 按需解码 MIME 多段正文（`text/plain` 优先，HTML 自动去标签兜底）并按字数截断 | 可控长度的正文摘录与截断标记 |

### 客户如何使用

- 「帮我查企业邮箱里最近一年来自 `hr@example.com`、包含“调薪”或“绩效”的邮件，只读模式。」
- 「列出我邮箱里所有的中文文件夹名称，看看归档邮件都在哪个目录。」
- 「用 IMAP 在全部文件夹里搜索 2025-01-01 到 2026-01-01 之间主题含“合同”的邮件，输出 Markdown 并附 300 字正文摘要。」

执行前客户需提供（或通过环境变量传入）：IMAP 主机名（`--host` / `SOIA_IMAP_HOST`）、邮箱账号（`--user` / `SOIA_IMAP_USER`），以及预先放入环境变量（默认 `SOIA_IMAP_PASSWORD`）或 macOS Keychain 的邮箱授权码。

### 依赖与安装

默认项目单技能：`npx skills add soia-team/soia-open-cwork-office-skills -a <agent> -s soia-cwork-imap-mail`（`<agent>` 换成明确宿主；仅明确选择全局时加 `-g`）。整域需明确选择：`claude plugin marketplace add soia-team/soia-open-skills && claude plugin install soia-cwork-office@soia`（Codex 用 `codex plugin add soia-cwork-office@soia`）。**WorkBuddy** 使用[专家安装说明](https://github.com/soia-team/soia-open-skills/blob/main/docs/install/workbuddy.md)，不由 npx 代装。上述命令不构成安装或发布授权。运行环境仅需 **Python 3.10+ 标准库**，无需安装任何第三方依赖；若使用 Keychain 凭据模式，需在 macOS 上运行并可用系统自带 `security` 命令。

### 私密信息与中间数据

- **零落盘凭据**：脚本不创建也不写入 `~/.config/soia-skills/soia-cwork-imap-mail/config.yml` 或 `.env`；密码/授权码仅在内存中通过 `--password-env`（默认 `SOIA_IMAP_PASSWORD`）或 `--keychain-service` + `--keychain-account`（调用 `security find-generic-password -w`）按次读取，绝不写入磁盘或打印到 `stdout`/`stderr`。
- **纯标准输出（Category E）**：检索结果默认仅输出到 `stdout`，不自动落盘；如客户需要保存整理结果，由客户明确指定交付路径后再写入，并避免把敏感邮件原文提交到公共仓库。

### 日志与完成回执

每次运行完成后向客户汇报：`started`（目标主机、脱敏账号、`readonly=True` 确认与检索范围）、`processed`（实际检索的文件夹与跳过的 `\Noselect` 或不可选文件夹）、`matched`（命中邮件数与是否受 `--limit` 截断）、`skipped/failed`（鉴权/连接/文件夹不存在等错误原因）及 `verification`（只读边界与脱敏核验结果）。

## 严格只读与安全边界

1. **只读硬约束**：`scripts/imap_search.py` 只包含 `LIST`、`SELECT(..., readonly=True)`、`SEARCH`、`FETCH(..., "(BODY.PEEK[])")` 与 `LOGOUT`；不包含任何 `STORE`、`EXPUNGE`、`DELETE`、`APPEND`、`COPY`、`MOVE` 或 SMTP 发信逻辑。
2. **凭据优先级与脱敏**：
   - 优先读取 `--password-env` 指定的环境变量（默认 `SOIA_IMAP_PASSWORD`）。
   - 若该环境变量未设置且传入了 `--keychain-service`，则调用 macOS `security find-generic-password -s <service> -a <account> -w`（`--keychain-account` 省略时默认取 `--user`）。
   - 严禁把密码直接写在命令行参数里，也严禁在日志、报错或回复中回显密码明文。
3. **客户端中文过滤**：国内企业邮 IMAP 服务器普遍不支持 RFC 6855 / UTF-8 `SEARCH`。本脚本服务端仅传 ASCII 日期条件（`SINCE`/`BEFORE`/`ALL`），发件人及中文关键词均在客户端解码 MIME 头与正文后精确过滤，确保跨邮箱兼容。

## CLI 用法

### 1. 列出全部邮箱文件夹（自动解码中文目录）

```bash
SOIA_IMAP_PASSWORD="<YOUR_APP_PASSWORD>" \
python3 <skill-path>/scripts/imap_search.py \
  --host imap.example.com \
  --user user@example.com \
  --list-folders \
  --format md
```

### 2. 单文件夹条件检索（附正文摘录，输出 Markdown）

```bash
SOIA_IMAP_PASSWORD="<YOUR_APP_PASSWORD>" \
python3 <skill-path>/scripts/imap_search.py \
  --host imap.example.com \
  --user user@example.com \
  --folder INBOX \
  --from hr@example.com \
  --query "调薪" \
  --since 2025-01-01 \
  --before 2026-12-31 \
  --limit 20 \
  --include-body \
  --body-max-chars 400 \
  --format md
```

### 3. 全邮箱跨文件夹搜索（使用 macOS Keychain，输出 JSON）

```bash
python3 <skill-path>/scripts/imap_search.py \
  --host imap.example.com \
  --user user@example.com \
  --keychain-service soia-imap-work \
  --keychain-account user@example.com \
  --all-folders \
  --query "年度考核" \
  --limit 30 \
  --format json
```

### 常用参数速查

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--host` | `$SOIA_IMAP_HOST` | IMAP 服务器域名 |
| `--port` | `993` / `$SOIA_IMAP_PORT` | IMAP4-SSL 端口 |
| `--user` | `$SOIA_IMAP_USER` | 登录邮箱地址 |
| `--password-env` | `SOIA_IMAP_PASSWORD` | 存放授权码的环境变量名 |
| `--keychain-service` | 无 | 环境变量未设时使用的 macOS Keychain Service |
| `--keychain-account` | 同 `--user` | macOS Keychain Account |
| `--list-folders` | 关闭 | 仅列出并解码全部文件夹 |
| `--folder` | `INBOX` | 指定单个文件夹（支持中文解码名或原始编码名） |
| `--all-folders` | 关闭 | 搜索全部可选文件夹（自动跳过 `\Noselect`） |
| `--from` | 无 | 按解码后发件人做不区分大小写子串过滤 |
| `--query` | 无 | 按解码后主题或纯文本正文做中文/英文关键词过滤 |
| `--since` / `--before` | 无 | 日期范围 `YYYY-MM-DD`（`--since` 含当天，`--before` 不含当天） |
| `--limit` | `20` | 最多返回命中条数（按最新邮件优先扫描） |
| `--include-body` | 关闭 | 返回正文纯文本摘录与 `body_truncated` 标记 |
| `--body-max-chars` | `500` | `--include-body` 摘录最大字符数 |
| `--format` | `json` | 输出格式：`json` 或 `md` |

## 常见邮箱 IMAP 主机参考

| 邮箱服务商 | IMAP 主机 | 端口（SSL） | 认证注意事项 |
|---|---|---|---|
| 网易 163 企业邮 | `imaphz.qiye.163.com`（或 `imap.qiye.163.com`） | `993` | 需在企业邮网页端开启客户端协议并使用客户端专用密码/授权码 |
| 腾讯企业邮 | `imap.exmail.qq.com` | `993` | 开启安全登录后需使用客户端专用密码，非网页登录密码 |
| QQ 邮箱 | `imap.qq.com` | `993` | 需在「设置 → 账户」开启 IMAP/SMTP 服务并生成 16 位授权码 |
| 网易个人邮箱（163/126） | `imap.163.com` / `imap.126.com` | `993` | 需开启 IMAP 并使用独立客户端授权密码 |
| 阿里企业邮 | `imap.qiye.aliyun.com` | `993` | 需开启 IMAP/SMTP；若启用三方客户端安全密码需使用专用密码 |
| Gmail | `imap.gmail.com` | `993` | 开启两步验证后需生成 App Password（或改用官方 OAuth2 通道） |
| Outlook / Microsoft 365 | `outlook.office365.com` | `993` | 仅支持仍开启基础认证/应用密码的租户；现代认证租户需走 Graph/OAuth2 |

## 排错指引

- **登录失败（`AUTHENTICATIONFAILED` / `Login failed`）**：绝大多数企业邮与个人邮要求使用**客户端授权码 / 专用密码**，而非网页登录密码；确认网页端已开启 IMAP 服务，并检查环境变量中无多余首尾空格或换行。
- **中文关键词搜不到或服务器报 `BAD CHARSET`**：本脚本默认已规避服务端 UTF-8 `SEARCH`，若某邮箱文件夹较多导致扫描慢，可优先配合 `--since` / `--before` 与具体 `--folder` 缩小服务端拉取窗口。
- **找不到中文文件夹**：先运行 `--list-folders` 查看解码后的精确目录名，再原样传给 `--folder`（或直接传 `raw_name`）。
- **连接超时或 SSL 握手失败**：核对 `--host`、端口 `993` 以及本机网络/代理是否拦截 IMAP SSL 流量，可适当增大 `--timeout`。
- **macOS Keychain 报错**：先用 `security find-generic-password -s <service> -a <account>`（不加 `-w`）确认条目元数据存在且未锁钥匙串。

## 验证与前向测试

提交或改动本技能后，运行单元测试（mock `IMAP4_SSL` 前向测试与契约验收）及仓库级审计：

```bash
python3 -m py_compile skills/soia-cwork-imap-mail/scripts/imap_search.py
python3 -m unittest tests.test_imap_mail -v
python3 scripts/generate_skill_catalog.py --check
python3 scripts/generate_expert_manifest.py --check
python3 scripts/audit_skills.py --strict
```
