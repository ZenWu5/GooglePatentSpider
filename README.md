# GooglePatentSpider

Google Patents 两阶段工具：

- `search`：按搜索词下载 Google Patents 官方 CSV
- `scrape`：消费官方 CSV，统一切换到英文专利页并抓取正文到 SQLite

## Usage

下载 CSV：

```bash
python main.py search --query '"nanopore sequencing" AND methylation'
```

指定输出路径：

```bash
python main.py search \
  --query '"nanopore sequencing" AND methylation' \
  --output gp-search.csv
```

从官方 CSV 抓取正文并写入 SQLite：

```bash
python main.py scrape \
  --input gp-search-20260410-050007.csv \
  --output patents.sqlite
```

只导出正文和日期：

```bash
python main.py scrape \
  --input gp-search-20260410-050007.csv \
  --output patents.sqlite \
  --mode content,dates
```

关闭断点续跑并自定义并发：

```bash
python main.py scrape \
  --input gp-search-20260410-050007.csv \
  --output patents.sqlite \
  --workers 50 \
  --no-resume
```

使用代理池、UA 池和最小延迟：

```bash
python main.py scrape \
  --input gp-search-20260410-050007.csv \
  --output patents.sqlite \
  --workers 20 \
  --proxy-file proxies.txt \
  --user-agent-file user_agents.txt \
  --min-delay 0.5
```

## Scrape Input

`scrape` 只接受 Google Patents 官方导出的 CSV，并要求至少包含：

- `result link`

程序会：

- 跳过首行 `search URL:` 元数据
- 从 `result link` 读取专利链接
- 将任意 `/zh`、`/jp`、`/kr` 等语言后缀统一切换成 `/en`
- 抓取英文正文

## Network Tuning

`scrape` 支持通过文件配置代理池和 User-Agent 池：

- `--proxy-file`：代理文件，一行一个代理 URL，例如 `http://127.0.0.1:8080`
- `--user-agent-file`：UA 文件，一行一个 User-Agent
- `--min-delay`：同一 worker 线程两次请求之间的最小间隔，单位秒

文件中的空行、前后空白和以 `#` 开头的注释行会被自动忽略。

未配置这些参数时，程序会继续使用默认请求头和原有请求行为。

当前 `scrape` 的并发模型基于异步请求；`--workers` 表示最大异步并发数，而不是线程数。

高并发抓取时，建议优先使用更保守的参数组合，例如：

- `--workers 10`
- `--min-delay 0.3`
- 配合多个可用代理和多组 UA

## Output

成功记录写入 `patents` 表，失败记录写入 `failures` 表。

SQLite 中会保留：

- `patent`：主键，标准化后的专利号
- `url`：实际访问的英文专利页 URL
- `record_json`：完整抓取结果

## Mode

`scrape --mode` 默认是 `content`，会导出：

- `patent`
- `url`
- `content`

可选分组：

- `content`
- `dates`
- `parties`
- `classification`
- `citations`
- `legal`
- `full`

例如：

- `--mode content,dates`
- `--mode full`

`record_json` 中的 `content` 结构如下：

```json
{
  "abstract": "...",
  "description": "...",
  "claims": "..."
}
```
