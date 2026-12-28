# 🕸️ Web Scraping & Rate Limiting

スクレイピングにおける「マナー（アクセス頻度の制限）」と「効率（キャッシュ）」を同時に実現します。

```python
import requests
import beautyspot as bs

# 毎分 20 回まで（3 秒に 1 回）
spot = bs.Spot("crawler", tokens_per_minute=20)

@spot.mark(retention="1d")     # 1 日経ったら取得し直す
@spot.consume(cost=1)
def fetch_page(url: str) -> str:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.text

# 連続で呼び出しても、自動的に待機時間が挿入されます
urls = [f"https://example.com/page/{i}" for i in range(10)]
for u in urls:
    html = fetch_page(u)
```

## ポイント

* **失敗は保存されません。** `raise_for_status()` などで例外が送出された場合、何も保存されず、次回の呼び出しで再び取得されます。エラーページを結果として保存してしまわないよう、失敗は例外にしてください。
* **途中で止まっても再開できます。** もう一度実行すれば、取得済みのページはキャッシュから返り、残りだけが取得されます。キャッシュから返るページは、回数制限を消費しません。
* **鮮度が必要なページには `retention` を指定します。** 指定しない場合、結果は無期限に保持されます。
* **セッションを引数で渡す場合**は、キーから除外します: `@spot.mark(keygen=bs.KeyGen.ignore("session"))`
