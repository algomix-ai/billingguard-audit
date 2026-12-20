// Run locally with npx tsx nextjs_prisma_export.ts > entitlements.json
// Never expose customer entitlement exports on an unauthenticated HTTP route.
import { PrismaClient } from "@prisma/client";

const prisma = new PrismaClient();

async function main() {
  const entitlements = await prisma.entitlement.findMany({
    select: { customerId: true, status: true, planKey: true, seats: true },
    orderBy: { customerId: "asc" },
  });

  const rows = entitlements.map(({ customerId, status, planKey, seats }) => ({
    customer_id: customerId,
    status,
    plan_key: planKey,
    seats,
  }));
  process.stdout.write(JSON.stringify(rows) + "\n");
}

main()
  .finally(() => prisma.$disconnect())
  .catch(() => {
    console.error("Entitlement export failed.");
    process.exitCode = 1;
  });
