# TestDock 自托管字体

工作台从本地加载以下字体，无需连接字体服务。字体的版权声明和许可全文见 [SIL Open Font License 1.1](OFL.txt)。

| 字体 | Fontsource 发行包 | 随附文件 |
| --- | --- | --- |
| Inter | `@fontsource-variable/inter@5.1.1` | `inter-latin.woff2` |
| JetBrains Mono | `@fontsource-variable/jetbrains-mono@5.1.1` | `jetbrains-mono-latin.woff2` |
| Montserrat | `@fontsource-variable/montserrat@5.1.1` | `montserrat-latin.woff2` |
| Cormorant Garamond | `@fontsource/cormorant-garamond@5.1.1` | `cormorant-garamond-400.woff2` 和 `cormorant-garamond-500.woff2` |

## 更新字体

在项目根目录执行。以 Inter 为例，先下载发行包并将候选字体解压到独立临时目录。

```sh
workdir="$(mktemp -d)"
npm pack @fontsource-variable/inter@5.1.1 --pack-destination "$workdir"
tar -xzf "$workdir/fontsource-variable-inter-5.1.1.tgz" -C "$workdir"
cmp "$workdir/package/files/inter-latin-wght-normal.woff2" assets/fonts/inter-latin.woff2
```

相同版本的文件应逐字节一致。升级时先核对目标版本、字体字重和发行包中的许可，再更新字体、版权声明、此表和平台发行摘要。
