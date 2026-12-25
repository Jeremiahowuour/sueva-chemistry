# Sueva Enterprises

Django retail and wholesale sales dashboards, one medicine catalog with shop-specific prices and inventory, and a role-gated management portal.

## Local setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
npm install
npm run css:build
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Sign in at `/accounts/login/`. Creating a Django superuser provisions an explicit `OWNER` profile and owner role group. Staff accounts and sales roles can be created from **Management → Staff & roles**. Available roles are Owner, Manager, Retail Cashier, Wholesale Clerk, and Dual Attendant. Doctor, Lab Tech, Ward Nurse, and Chief Pharmacist role/group hooks are present for later hospital workflows.

## Access boundaries

- **Owner:** Management and both sales dashboards, product pricing, staff management, stock, and financial metrics.
- **Manager:** Stock intake, stock/expiry alerts, and audit history. No buying prices, cost data, profit reports, staff manager, or sales dashboards.
- **Retail Cashier:** Retail only; redirected to `/sales/retail/`.
- **Wholesale Clerk:** Wholesale only; redirected to `/sales/wholesale/`.
- **Dual Attendant:** Can switch between Retail and Wholesale; no management or profit access.

Role profiles are synchronized to Django Groups (`sueva:<role>`) and model permissions. Sensitive screens are also guarded by role checks; the Django admin is restricted to users with an explicit Owner role.

## Inventory and sales

- Each medicine is added once to the global catalog and becomes selectable in every shop. Stock batches, buying costs, retail/wholesale prices, reorder levels and retail safety reserves remain shop-specific.
- Medicine setup contains only the catalog identity and pack details. Owners enter the selected shop's cost, selling prices and stock thresholds on stock intake.
- Batch intake records per-batch base-unit buying cost, expiry, and a stock location (default `Main Chemist`; locations can represent future departments).
- Completed sales deduct unexpired active batches by FEFO. Batch allocations preserve actual cost for profit reports. Expiry on or before today is not sellable.
- Retail and wholesale quantities and selling prices are both per base unit. The payable total updates as staff select medicines and quantities; buying cost and profit remain owner-only.
- Wholesale requires buyer name and phone and respects the configured minimum pack count (converted to base units) and retail stock reserve. Held drafts do not reserve stock; completing a draft rechecks current stock and FEFO.
- Retail supports Cash and M-Pesa. Wholesale also supports Credit.
- The optional `CustomerOrPatient` foreign key is a hook for later hospital/customer records.
- Management KPI cards link to filtered stock/sales views and refresh counts every 20 seconds via `/admin-portal/stats.json`. Profit fields are included only for Owner-role users.
- Owners can undo completed sales from the management dashboard within two hours. Reversals restore each quantity to the exact batch used by FEFO, mark the sale as reversed, and write an audit event; drafts, already reversed sales, and expired undo windows are rejected.
- Staff have read-only stock, expiry/low-stock alerts, and completed sales history for their assigned shops at `/staff/overview/` and `/staff/sales-history/`. Only Owners can use the history print view; inventory cost and profit are excluded from these pages.
- Every staff account has a profile and password page at `/accounts/profile/` and `/accounts/password/`. Owners can create, edit, deactivate, or delete staff and manage product and batch records from the Management Portal.
- Batch numbers are optional. Products created by an Owner return to the medicine list; stock received by an Owner returns to the stock batch list.
- Owners can create, edit, and deactivate/delete physical shops from **Management → Shops**. Products, stock, and sales are scoped to a shop; Owners can sell at any active shop, while staff can only use shops assigned to their profile. A shop's address is separate; internal stock/department locations remain configurable stock-location records.

## Database upgrade

The checked-in migrations are additive and preserve existing rows:

- `0002` renames existing product price/reorder columns, maps old `retail`/`wholesale`/`dual` role values, adds new fields, creates the default location, and snapshots existing batch cost from the product's current buying price.
- `0003` enforces a positive wholesale minimum.
- `0004` makes stock batch numbers optional without changing existing batch identifiers.
- `0005` creates profiles for existing accounts that do not yet have one, assigning existing superusers to Owner and other accounts to Retail Cashier.
- `0006` adds physical shops and shop assignments, placing existing stock and sales in **Main Chemist** and assigning existing staff there.
- `0007` gives products a shop, clones existing products only for shops with stock or sales, and updates those existing batch/sale-item references to the matching shop copy without deleting product, batch, or sale records.
- `0008` creates one global medicine record per SKU and keeps shop-specific product/price records. Existing product, batch and sale rows are retained; shop records are added where needed so each medicine can be selected in every shop.
- `0009` converts each shop's stored wholesale pack price to a per-base-unit price and expands per-unit price precision. It retains historical sale lines and stock records.

The sale-undo feature uses the existing sale status column and batch-allocation records; it requires no new migration.

Migrations `0007` through `0009` have not been run against the configured or hosted database. Back up the production database before applying them; they create shop-specific product/catalog rows, update references where needed, and convert saved wholesale prices, but do not delete existing product, batch, or sale records.

On an existing database, back it up and run:

```powershell
python manage.py migrate
```

Existing sale-item costs are retained. Historical stock batches did not previously store their own buying price, so their initial batch cost is backfilled from the product buying price available at migration time.

Do not store staff passwords in source control or documentation. Create or update credentials through the normal account-management workflow.

## Tests

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

For production, set `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=0`, and `DJANGO_ALLOWED_HOSTS`, configure a production database and HTTPS, then run `python manage.py collectstatic`.


