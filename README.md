# BillingGuard Audit

BillingGuard checks Stripe billing settings and application access locally.
It only reads Stripe data. It never sends your audit to a BillingGuard server.

- **PyPI**: https://pypi.org/project/billingguard-audit/ (`pip install billingguard-audit`)
- **Interactive Browser Demo & Overview**: https://billingguard.algomixai.com/
- **Zero runtime dependencies**: Python 3.10+ stdlib only, MIT license

![BillingGuard Audit CLI demo output](https://raw.githubusercontent.com/algomix-ai/billingguard-audit/main/docs/screenshots/demo-audit.png)

## Quickstart | クイックスタート

### EN

**10 seconds, offline demo**

```bash
pip install billingguard-audit
billingguard-audit --demo
```

**30 seconds, Stripe-only audit**

```bash
billingguard-audit --stripe-cli
```

Use an authenticated Stripe CLI session. BillingGuard runs only `stripe get`
requests. It checks webhook configuration, prices and coupons. Without
`--app-state`, it reports the subscription count and warns that it skipped
entitlement drift checks. This also applies to `--stripe-snapshot` and
`--stripe-key-env`.

**1 minute, compare application access**

```bash
billingguard-audit --stripe-cli --app-state entitlements.json
```

Supply a JSON array or CSV with `customer_id` and `status`. Add `plan_key` and
`seats` to compare plans and quantities. An empty array means nobody has access.

Adapt the export templates in `billingguard/templates/` to your schema.
Use `postgres_entitlements.sql` or `supabase_entitlements.sql` for CSV.
For Next.js with Prisma, copy `nextjs_prisma_export.ts` into your app and run
`npx tsx nextjs_prisma_export.ts > entitlements.json` locally. Keep exports
private and out of version control.

**Restricted key in CI/CD**

Store a read-only restricted key in the environment variable named by
`--stripe-key-env`. With `--fail-on-drift`, a FAIL report exits with code 2.

```bash
billingguard-audit --stripe-key-env STRIPE_READONLY_KEY \
  --app-state entitlements.json --fail-on-drift
```

The JSON decoder discards email, name, phone, address, card, token and unknown
fields. Reports can include billing IDs, so keep personal data out of IDs and
plan names.

### JA

**10秒でオフラインデモ**

```bash
pip install billingguard-audit
billingguard-audit --demo
```

**30秒で Stripe のみを監査**

```bash
billingguard-audit --stripe-cli
```

認証済みの Stripe CLI で読み取り専用の `stripe get` だけを実行し、Webhook 設定、
価格、クーポンを点検します。`--app-state` を省略すると、契約数を表示し、
アプリ権限のドリフト照合をスキップしたことを警告します。`--stripe-snapshot` と
`--stripe-key-env` でも同様です。

**1分でアプリ権限と照合**

```bash
billingguard-audit --stripe-cli --app-state entitlements.json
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

読み取り専用の制限付きキーを環境変数に保存します。`--fail-on-drift` を指定すると
判定が FAIL の場合に終了コード 2 を返します。

```bash
billingguard-audit --stripe-key-env STRIPE_READONLY_KEY \
  --app-state entitlements.json --fail-on-drift
```

メール、氏名、電話番号、住所、カード情報、トークンなど、許可リストにない項目は
JSON のデコード時に破棄します。レポートには請求関連の ID が含まれるため、
ID やプラン名に個人情報を含めないでください。
