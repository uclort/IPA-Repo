# Uclort IPA Repo

个人自用 iOS IPA 自动订阅源，适配 **Feather**、**LCSign**、**AltStore**、**SideStore**、**ESign** 等签名工具。

## 订阅地址

任选以下一个链接添加到 Feather / LCSign 订阅源即可：

- **GitHub Pages（推荐）**：`https://uclort.github.io/IPA-Repo/apps.json`
- **GitHub Pages 根路径**：`https://uclort.github.io/IPA-Repo/`
- **GitHub Raw 直链**：`https://raw.githubusercontent.com/uclort/IPA-Repo/main/apps.json`

## 特性

- **每 6 小时自动巡检 & 新增即抓**：GitHub Actions 通过 `0 */6 * * *` 定时检查 `subscriptions.json` 中的上游仓库；每次向 `subscriptions.json` 新增订阅源并推送后，也会立即触发自动抓取该订阅源最近最多 `max_versions`（默认 10）个包含 `.ipa` 的历史 Release。
- **跳过无 IPA 的 Release**：若上游最新 Release 不含 `.ipa` 产物（如仅发布 Android/桌面端或产物尚未上传完成），脚本会自动向前查找最近一条包含 `.ipa` 的 Release，不会误跳过。
- **自动搬运 IPA 与更新说明（支持免费简体中文翻译）**：自动抓取并发布到本仓库 Releases，保留上游完整更新说明、发布时间、文件大小与最低 iOS 版本（`minOSVersion`）；若更新说明为繁体中文（纯离线 OpenCC 繁转简）或外文（免费免 Key 翻译），会自动按统一双语规范（`### 更新内容（Google 翻译，仅供参考）` / `### 更新内容（OpenCC 繁转简，仅供参考）` 在前、`---` 上下空行、`### What's Changed` / `### 原文` 在后）拼接，已包含简体中文的中英双语说明（如 HentaiPark、Mori）则自动跳过，且结果缓存在 `metadata.json` 中避免重复翻译。
- **支持自定义软件名称**：每个订阅项均可独立配置 `name`、`developer`、`subtitle`、`description`、`icon_url`、`tint_color` 等展示信息；修改 `subscriptions.json` 推送后自动触发重生成。
- **自动提取高清图标并转标准 PNG**：参考并升级了从 IPA 内提取图标的方案，自动解析 `Payload/*.app/Info.plist` 选取最高分辨率主图标，内置 **Apple CgBI → 标准 RGBA PNG** 解码转换（解决部分 IPA 图标在网页或签名工具中无法正常显示的问题），并在缺失时自动回退至 iTunes API / 仓库头像。
- **按更新时间动态排序**：`apps.json` 中的应用列表不按配置文件固定顺序排列；新增订阅源首次抓取时自动置顶，后续每次任意应用抓取到新版本更新时自动按最新更新时间倒序排到最上方。
- **自动清理失效版本**：如果手动删除了本仓库的某个 Release，下次同步会自动从 `apps.json` 移除对应历史版本。

## 如何管理订阅源

编辑 [`subscriptions.json`](./subscriptions.json) 中的 `subscriptions` 数组即可：

```json
{
    "repo": "owner/repo",
    "name": "自定义软件名称（留空则自动读取 IPA 内部名称）",
    "developer": "开发者名称（留空则默认取仓库 owner）",
    "subtitle": "一句话简介（留空则默认取上游仓库简介）",
    "description": "详细介绍（留空则默认取上游仓库简介）",
    "asset_pattern": "\\.ipa$",
    "include_prerelease": true,
    "max_versions": 10,
    "icon_url": "留空则自动从 IPA 提取并保存到 icons/<bundleId>.png",
    "tint_color": "#007AFF",
    "last_tag": ""
}
```

### 字段说明

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `repo` | 是 | 上游 GitHub 仓库，格式 `owner/repo` |
| `name` | 否 | 展示在 Feather / LCSign 与 Release 标题中的软件名称，支持中文；留空时自动读取 IPA 内 `CFBundleDisplayName` / `CFBundleName` |
| `developer` | 否 | 开发者名称，留空默认使用上游仓库 owner |
| `subtitle` | 否 | 简短介绍，留空默认使用上游仓库 description |
| `description` | 否 | 详细介绍，留空默认使用上游仓库 description |
| `asset_pattern` | 否 | 匹配 IPA 产物的正则表达式，默认 `\\.ipa$` |
| `version_strip_regex` | 否 | 可选正则，用于从上游 tag 提取版本号时剥离特定后缀（如 `"-ios$"` 将 `v1.2.1-ios` 提取为 `1.2.1`） |
| `include_prerelease` | 否 | 是否包含 Pre-release，默认 `true`；抓取的 Pre-release 会在本仓库 Release 标题中标注 `[Pre-release]`，并在 `apps.json` 的 `version` 字段中标注 `(Pre-release)` |
| `auto_translate` | 否 | 是否自动为非简体中文更新说明拼接简体中文，默认 `true`（已含简体中文的说明自动跳过） |
| `max_versions` | 否 | 单个应用在 `apps.json` 中保留的最大历史版本数，默认 `10`，`0` 表示全部保留 |
| `icon_url` | 否 | 手动指定图标链接；留空则自动提取 IPA 图标至 `icons/<bundleId>.png` |
| `tint_color` | 否 | 主题强调色（十六进制，如 `#007AFF`） |
| `last_tag` | 自动 | 脚本自动记录最近一次同步的上游 tag，新增订阅时留空即可 |
