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

Supply a JSON array or CSV with `customer_id` and `status`. Add `plan_key` or
`price_id`, and `seats`, to compare plans and quantities. An empty array means
nobody has access.

`--price-map` links price IDs to your plan names. It takes a JSON file or inline
JSON, for example `--price-map '{"price_pro":"pro"}'`.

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

An explicit `subscription_id` link, the same `price_id` or the same mapped plan
counts as a match. If the matched subscription has moved to a different price
(for example monthly to yearly), a `PLAN_OR_SEAT_MISMATCH` (`HIGH`, `FAIL`) is
reported next to the grace period.

**How rows and subscriptions are paired**

Each app row is paired with at most one current subscription item, choosing the
pairing with the most exact price matches, then the most plan or
`subscription_id` matches, then the fewest rows left unpaid, then the fewest
`HIGH` findings, then the fewest unknown extra-seat amounts, then the smallest
known extra-seat leak. Findings are counted per app row here, before findings that
share a cause are combined into one, so the number of `HIGH` findings in the report
is not guaranteed to be the minimum. When pairings tie, the IDs
named in a finding may vary, but not the status, the number of unpaid,
missing-access and `HIGH` findings, or the leak totals. This is exact for customers
with up to 100 app rows and 100 subscription items, ended ones included; larger
customers may be paired without comparing seats, which keeps the unpaid count but
can add avoidable seat or missing-access findings.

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
  - If the granted plan has known prices but the active subscription uses a
    price missing from the map, the report is `FAIL` (`PLAN_OR_SEAT_MISMATCH`,
    `HIGH`) and names that price; customers with this cause are combined into one
    finding. It may be a legacy price of the same plan, so this is not reported
    as non-payment. Map every price you have sold,
    including legacy prices.
  - Without such evidence, customers who also have a past or overdue
    subscription at another price are combined into one `WARN`. A customer with
    a single active subscription and no conflicting history stays `PASS`, even
    though the plan itself was not verified.
  - Rows with neither `plan_key` nor `price_id` cannot show which product they
    grant. If such a customer also has a past or overdue subscription at another
    price, the report is one combined `WARN` that asks you to export one of them.
    A customer who returned at the same price, or to the same mapped plan, stays
    `PASS`.
  - An app-state `subscription_id` is trusted as proof of the link, so an
    unmapped price on that subscription is not reported by itself.
- Leak amounts are shown as unknown (`unpriced` in text, `null` in JSON) when
  there is no evidence for one price. Examples are a price ID listed with
  different amounts, or a row without plan or price for a customer with several
  past prices. Each past subscription is counted for one row only. Where the
  pairing is exact, a past subscription with a known amount is used before one
  without that fits equally well.
- A subscription item that appears twice in the snapshot, as in overlapping
  exports, is counted once. If the records of a subscription disagree, the report
  is at least `WARN`, and a warning lists these subscriptions. The result for them
  may be incomplete: export the Stripe data again in one run. Until then:
  - Each item list is one copy, and all flat rows of the subscription together are
    another. An item counts as current only if every copy has it with the same
    customer, price and plan. Otherwise it counts as ended.
  - The least favourable status in any record applies to the whole subscription,
    and the lowest quantity to each item. Amounts that differ are unknown.
  - Flat rows with different prices and no `si_...` item ID are read as different
    items of one subscription, not as a conflict.
- Custom price IDs may contain spaces, `/`, `:` and non-Latin text such as
  Japanese. API keys, webhook signing secrets (`whsec_...`, also in item IDs), control characters,
  line breaks, values containing `@` and values over 255 characters are rejected. Text output quotes IDs that contain
  spaces or punctuation and escapes `"` as `\"`. JSON `price_id` fields keep the
  exact value.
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

`customer_id` と `status` を含む JSON 配列または CSV を指定します。`plan_key` または
`price_id` と、`seats` を追加するとプランと席数も比較できます。空の配列は権限を持つ
利用者がいないことを意味します。

`--price-map` は価格 ID とアプリのプラン名を対応付けます。JSON ファイルのほか、
`--price-map '{"price_pro":"pro"}'` のように JSON を直接指定できます。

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

`subscription_id` による明示的な紐付け、同じ `price_id`、または対応表で同じプランで
あれば一致とみなします。一致した契約の価格が変わっている場合（月額から年額への変更など）は、
猶予期間に加えて `PLAN_OR_SEAT_MISMATCH`（`HIGH`、`FAIL`）も報告します。

**行と契約の対応付け**

アプリ状態の各行は現在の契約アイテム1件までと対応付け、価格の完全一致、プランまたは
`subscription_id` の一致、契約のない行の少なさ、`HIGH` の検出の少なさ、金額不明の超過席数の少なさ、
金額が分かる超過席数の漏れ額の少なさの順に、最も良い組み合わせを選びます。検出は、同じ原因のものを1件に
まとめる前に行ごとに数えるため、レポートの `HIGH` の件数が最小になるとは限りません。同じ条件の組み合わせが複数ある場合、検出に表示される ID は変わり得ますが、判定、
未払い・権限なし・`HIGH` の件数、漏れ額の合計は変わりません。この結果は、100行と契約アイテム100件（終了した
契約を含む）までの顧客では厳密です。それより大きい顧客では席数を比較せずに対応付けることがあり、
未払いの件数は変わりませんが、避けられるはずの席数や権限なしの検出が出ることがあります。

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
  - 付与したプランの価格が分かっていて、有効な契約の価格が対応表にない場合は、その価格を
    示して `FAIL`（`PLAN_OR_SEAT_MISMATCH`、`HIGH`）とします。同じ原因の顧客は1件に
    まとめます。同じプランの旧価格の
    可能性があるため、未払いとは断定しません。旧価格を含め、販売したすべての価格を対応表に
    登録してください。
  - そのような根拠がなく、別価格の過去または支払い遅延の契約もある顧客は、1件の `WARN` に
    まとめて報告します。有効な契約が1件だけで矛盾する履歴がない顧客は、プラン自体を確認
    できていなくても `PASS` のままです。
  - `plan_key` も `price_id` もない行からは、どの商品の権限かを判断できません。その顧客に
    別価格の過去または支払い遅延の契約もある場合は、どちらかの出力を求める1件の `WARN` に
    まとめます。同じ価格、または対応表で同じプランに戻った顧客は `PASS` のままです。
  - アプリ状態の `subscription_id` は紐付けの証拠として扱うため、その契約の価格が対応表に
    ないだけでは報告しません。
- 価格を1つに特定できる証拠がない場合、漏れ額は不明（テキストでは「金額不明」、JSON では
  `null`）とします。同じ価格 ID に異なる金額がある場合や、プランも価格もない行の顧客に
  複数の過去価格がある場合などです。過去の契約は、それぞれ1行分だけに計上します。対応付けが
  厳密な範囲では、行に同じ程度当てはまる過去の契約のうち、金額が分かるものを優先します。
- 出力範囲の重複などでスナップショットに2回現れる契約アイテムは、1件として数えます。同じ契約の
  記録が食い違う場合、判定は `WARN` 以上になり、該当する契約を警告に表示します。これらの契約の
  結果は不完全な可能性があるため、Stripe のデータを1回で出力し直してください。それまでは次のように扱います。
  - アイテム一覧はそれぞれ1つの写し、同じ契約の一覧形式でない行は全体で1つの写しとします。すべての写しに
    同じ顧客・価格・プランで含まれるアイテムだけを現在のものとし、それ以外は終了したものとして扱います。
  - 契約全体に、記録の中で最も不利な状態を適用し、各アイテムには最も少ない数量を使います。食い違う金額は
    不明とします。
  - 価格が異なり `si_...` のアイテム ID がない行は、食い違いではなく、1つの契約の別々のアイテムとみなします。
- 独自の価格 ID には、空白、`/`、`:`、日本語などの文字を使えます。API キー、
  Webhook の署名シークレット（`whsec_...`、アイテム ID も対象）、制御文字、改行、`@` を含む値、255文字を超える値は拒否します。テキスト出力では、空白や
  記号を含む ID を引用符で囲み、`"` を `\"` と表示します。JSON の `price_id` は元の値のままです。
- プラン・価格が一致する `past_due` 契約単独では `WARN` として報告するため、督促中
  であることだけで `--fail-on-drift` が CI を失敗させることはありません（超過席数や
  別プラン不一致がある場合は `FAIL` になります）。
- Stripe のエンドポイント一覧には配信件数が含まれないため、Webhook の失敗率は
  スナップショットに `failed_deliveries` と `total_deliveries` がある場合のみ確認します。
