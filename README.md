# BillingGuard Audit

[Live Demo](https://billingguard.algomixai.com/) ·
[PyPI](https://pypi.org/project/billingguard-audit/) ·
[GitHub](https://github.com/algomix-ai/billingguard-audit)

BillingGuard checks Stripe billing settings and application access locally.
It only reads Stripe data. The CLI never sends your audit to a BillingGuard
server. (The Live Demo on the website audits a synthetic 1,000-subscription
sample dataset on our server; no real Stripe or customer data is involved.)

![BillingGuard CLI demo audit](https://raw.githubusercontent.com/algomix-ai/billingguard-audit/main/docs/screenshots/demo-audit.png)

## Quickstart | クイックスタート

### EN

**10 seconds, offline demo**

```bash
pip install billingguard-audit
billingguard-audit --demo
```

**30 seconds, Stripe-only audit**

```bash
billingguard-audit --stripe-cli          # sandbox (test) mode
billingguard-audit --stripe-cli --live   # live mode
```

Use an authenticated Stripe CLI session. BillingGuard runs only `stripe get`
requests. By default `--stripe-cli` audits the Stripe CLI's SANDBOX (test)
mode and warns that live subscriptions were not audited; add `--live` to audit
live mode. Every report states its mode (`DEMO`, `SNAPSHOT`, `SANDBOX`, `TEST`
or `LIVE`; JSON output includes a `mode` field).

It checks webhook configuration, prices and coupons. Without `--app-state`, it
reports the subscription count and warns that it skipped entitlement drift
checks. This also applies to `--stripe-snapshot` and `--stripe-key-env`.

**1 minute, compare application access**

```bash
billingguard-audit --stripe-cli --live --app-state entitlements.json
```

Supply a JSON array or CSV with `customer_id` and `status`. Add `plan_key` and
`seats` to compare plans and quantities. An empty array means nobody has access.

Adapt the export templates in `billingguard/templates/` to your schema.
Use `postgres_entitlements.sql` or `supabase_entitlements.sql` for CSV.
For Next.js with Prisma, copy `nextjs_prisma_export.ts` into your app and run
`npx tsx nextjs_prisma_export.ts > entitlements.json` locally. Keep exports
private and out of version control.

**Restricted key in CI/CD**

Create a Stripe restricted key (`rk_test_...` or `rk_live_...`) with exactly
these four permissions set to **Read**:

| Resource | Permission |
| --- | --- |
| Subscriptions | Read |
| Prices | Read |
| Coupons | Read |
| Webhook Endpoints | Read |

No `Customers` permission is needed. A missing permission produces an HTTP 403
error that names the permissions to grant. Store the key in the environment
variable named by `--stripe-key-env`. With `--fail-on-drift`, a FAIL report
exits with code 2.

```bash
billingguard-audit --stripe-key-env STRIPE_READONLY_KEY \
  --app-state entitlements.json --fail-on-drift
```

`billingguard/templates/github_actions_nightly.yml` exports entitlements at
runtime into `$RUNNER_TEMP`, writes the JSON report to a temporary file, and
prints only the aggregate summary so billing IDs stay out of CI logs.

**Past-due subscriptions**

A `past_due` subscription is in Stripe's payment retry (dunning) window.
When it matches the entitlement's plan/price, BillingGuard reports it as
`PAST_DUE_GRACE_PERIOD` (`WARN`) rather than `UNPAID_ACTIVE_DRIFT`: it is not
counted as revenue leakage and is not a prompt to revoke access. Unrelated
plans/add-ons and unbilled seat overages still report `HIGH`/`CRITICAL`
(`FAIL`).

**Privacy**

The JSON decoder discards email, name, phone, address, card, token and unknown
fields, so reports exclude names, emails, phone numbers, addresses and card
details. Local reports do retain Stripe billing IDs such as `cus_...` and
`sub_...` (pseudonymous identifiers), so keep personal data out of IDs and
plan names, and treat reports as internal data.

**Known limitations**

- Multi-item subscriptions (for example a base plan plus add-ons) are expanded
  into one record per item. Each item needs its own app-state row (with
  `price_id`); otherwise an add-on item is reported as `PAID_INACTIVE_DRIFT`.
- Intentional `$0` prices are flagged as pricing hazards unless marked
  `is_free=true` or mapped with `--price-map '{"price_basic":"free"}'`.
- Webhook endpoints that intentionally subscribe to a narrow event set are
  reported if they lack any of `customer.subscription.updated`,
  `customer.subscription.deleted` or `invoice.payment_failed`.
- Supply `--price-map` or include `price_id` in your app-state file whenever a
  customer can hold multiple plans or add-ons; without price-to-plan mapping,
  BillingGuard cannot distinguish separate plans by `plan_key` alone.
- Matching `past_due` subscriptions by themselves report `WARN` (so
  `--fail-on-drift` does not fail CI solely for subscriptions in dunning), while
  seat overages or mismatched plans/prices still report `FAIL`.
- Stripe's endpoint list omits delivery counts, so webhook failure rates are
  only checked when a snapshot supplies `failed_deliveries` and
  `total_deliveries`.

### JA

[ライブデモ](https://billingguard.algomixai.com/) ·
[PyPI](https://pypi.org/project/billingguard-audit/) ·
[GitHub](https://github.com/algomix-ai/billingguard-audit)

BillingGuard は Stripe の課金設定とアプリの権限をローカルで点検します。Stripe の
データは読み取るだけで、CLI が監査結果を BillingGuard のサーバーへ送ることはありません。
（Web サイトのライブデモは、合成した 1,000 件のサンプル契約データをサーバー側で監査します。
実際の Stripe データや顧客データは扱いません。）

**10秒でオフラインデモ**

```bash
pip install billingguard-audit
billingguard-audit --demo
```

**30秒で Stripe のみを監査**

```bash
billingguard-audit --stripe-cli          # サンドボックス（テスト）モード
billingguard-audit --stripe-cli --live   # 本番モード
```

認証済みの Stripe CLI で読み取り専用の `stripe get` だけを実行します。`--stripe-cli`
は既定で Stripe CLI の SANDBOX（テスト）モードを監査し、本番の契約を監査していない
ことを警告します。本番モードを監査するには `--live` を追加します。レポートには常に
モード（`DEMO`、`SNAPSHOT`、`SANDBOX`、`TEST`、`LIVE`。JSON 出力では `mode` 項目）
が表示されます。

Webhook 設定、価格、クーポンを点検します。`--app-state` を省略すると、契約数を表示し、
アプリ権限のドリフト照合をスキップしたことを警告します。`--stripe-snapshot` と
`--stripe-key-env` でも同様です。

**1分でアプリ権限と照合**

```bash
billingguard-audit --stripe-cli --live --app-state entitlements.json
```

`customer_id` と `status` を含む JSON 配列または CSV を指定します。`plan_key` と
`seats` を追加するとプランと席数も比較できます。空の配列は権限を持つ利用者が
いないことを意味します。

`billingguard/templates/` のエクスポート用テンプレートをスキーマに合わせてください。
CSV には `postgres_entitlements.sql` または `supabase_entitlements.sql` を使います。
Next.js と Prisma の場合は `nextjs_prisma_export.ts` をアプリにコピーし、
`npx tsx nextjs_prisma_export.ts > entitlements.json` をローカルで実行します。
出力ファイルは非公開で管理し、バージョン管理から除外してください。

**CI/CD で制限付きキーを使う場合**

Stripe の制限付きキー（`rk_test_...` または `rk_live_...`）を作成し、次の4つの
権限だけを **読み取り（Read）** に設定します。

| リソース | 権限 |
| --- | --- |
| Subscriptions | Read |
| Prices | Read |
| Coupons | Read |
| Webhook Endpoints | Read |

`Customers` の権限は不要です。権限が不足している場合は、付与すべき権限を示した
HTTP 403 エラーを表示します。キーは `--stripe-key-env` で指定した環境変数に保存します。
`--fail-on-drift` を指定すると判定が FAIL の場合に終了コード 2 を返します。

```bash
billingguard-audit --stripe-key-env STRIPE_READONLY_KEY \
  --app-state entitlements.json --fail-on-drift
```

`billingguard/templates/github_actions_nightly.yml` は実行時に権限データを
`$RUNNER_TEMP` へエクスポートし、JSON レポートを一時ファイルに書き出して、集計サマリー
だけをログに表示します。請求 ID が CI ログに残ることはありません。

**支払い遅延（past_due）の契約**

`past_due` の契約は Stripe の決済再試行（督促）期間中です。アプリ権限のプラン・価格と
一致する `past_due` 契約は `UNPAID_ACTIVE_DRIFT` ではなく `PAST_DUE_GRACE_PERIOD`
（`WARN`）として報告し、売上漏れ計上や即時停止の案内は行いません。別プラン／アドオンの
不一致や超過席数がある場合は、引き続き `HIGH`/`CRITICAL`（`FAIL`）として検出します。

**プライバシー**

メール、氏名、電話番号、住所、カード情報、トークンなど、許可リストにない項目は
JSON のデコード時に破棄するため、レポートに氏名、メール、電話番号、住所、カード情報は
含まれません。ただし、ローカルのレポートには `cus_...` や `sub_...` などの Stripe 請求 ID
（仮名化された識別子）が残るため、ID やプラン名に個人情報を含めず、レポートは社内データ
として扱ってください。

**既知の制限**

- 複数アイテムの契約（基本プランとアドオンなど）はアイテムごとの記録に展開します。
  各アイテムに対応するアプリ状態の行（`price_id` 付き）がない場合、アドオンのアイテムは
  `PAID_INACTIVE_DRIFT` として報告されます。
- 意図的な `$0` の価格は、`is_free=true` を指定するか
  `--price-map '{"price_basic":"free"}'` で対応付けない限り、価格の危険として報告します。
- 意図的に限られたイベントだけを購読する Webhook エンドポイントでも、
  `customer.subscription.updated`、`customer.subscription.deleted`、
  `invoice.payment_failed` のいずれかが欠けていれば報告します。
- 1人の顧客が複数のプランやアドオンを契約し得る環境では、`--price-map` を指定するか
  アプリ状態に `price_id` を含めてください。価格とプランの対応表がない場合、`plan_key`
  だけでは別プラン・アドオンを区別できません。
- プラン・価格が一致する `past_due` 契約単独では `WARN` として報告するため、督促中
  であることだけで `--fail-on-drift` が CI を失敗させることはありません（超過席数や
  別プラン不一致がある場合は `FAIL` になります）。
- Stripe のエンドポイント一覧には配信件数が含まれないため、Webhook の失敗率は
  スナップショットに `failed_deliveries` と `total_deliveries` がある場合のみ確認します。
