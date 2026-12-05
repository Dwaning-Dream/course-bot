# 第三方组件与数据声明

本项目自身以 MIT 许可发布（见 `LICENSE`）。随仓库分发或运行依赖的第三方作品如下，
其版权归各自作者所有，本项目仅按原许可使用。

---

## 1. `data/cxsecret/table.json` — 字形对照表

| 项 | 内容 |
|---|---|
| 作者 | wyn665817 |
| 命名空间 | wyn665817@163.com |
| 许可 | MIT |
| 版本 | 20220515.1 |
| 内容 | 20 906 条形码 → 字形编号映射 |

以上作者、许可与版本信息取自该文件自带的元数据字段（`author` / `namespace` /
`license` / `version`），原文照录。该表按 MIT 许可分发，使用时请保留上述署名。

用途：学习通 `font-cxsecret` 加密字体中，字形轮廓路径 MD5 → 字符的对照关系。
没有该表，题干与选项无法从乱码还原。

若需完全自行生成同类对照表而不依赖此数据，可运行 `tools/generate_table.py`，
它使用 SIL OFL 1.1 授权的思源黑体（Source Han Sans CN Normal）现场计算映射。

## 2. `data/cxsecret/cxsecret-ceramic.ttf` — 字体样本

| 项 | 内容 |
|---|---|
| 版权 | Copyright 2014 Adobe Systems Incorporated. All Rights Reserved. |
| 许可 | Apache License, Version 2.0 |
| 用途 | 解密算法的测试样本（验证 cmap/glyf 解析正确） |

以上信息取自字体文件的 name 表，原文照录。Apache-2.0 允许再分发，保留本声明即可。

## 3. 思源黑体（Source Han Sans）— 仅运行 `tools/generate_table.py` 时需要

| 项 | 内容 |
|---|---|
| 版权 | Copyright 2014-2021 Adobe (http://www.adobe.com/), with Reserved Font Name 'Source' |
| 许可 | SIL Open Font License, Version 1.1 |

**不随本仓库分发。** 需使用者自行安装或指定字体路径，按 OFL 1.1 使用。

---

## 运行时依赖

Python 第三方库（PySide6、Playwright、requests、PyYAML、fontTools、pytest、PyInstaller）
以 `requirements.txt` 声明，各自遵循其原许可，不在本仓库内分发。
