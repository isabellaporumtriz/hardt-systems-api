import { api } from "@/lib/api/client";

export type StoreResource = "overview" | "orders" | "payments" | "inventory" | "catalog" | "reservations" | "financial-events" | "customers" | "access" | "order-history" | "access-history";
export type StoreRow = Record<string, string | number | boolean | null>;
export type StorePage = { items: StoreRow[]; page: number; limit: number; has_more: boolean };
export type StoreOverview = {
  confirmed_cents: string;
  approved_payments: number;
  pending_payments: number;
  orders_by_status: Record<string, number>;
  available_assets: number;
  reserved_assets: number;
  review_assets: number;
  reconciliation_alerts: number;
  order_alerts: number;
  access_alerts: number;
};

export async function getHardtStore(
  resource: "overview", params: Record<string, string | number>, signal: AbortSignal,
): Promise<StoreOverview>;
export async function getHardtStore(
  resource: Exclude<StoreResource, "overview">, params: Record<string, string | number>, signal: AbortSignal,
): Promise<StorePage>;
export async function getHardtStore(
  resource: StoreResource, params: Record<string, string | number>, signal: AbortSignal,
) {
  const response = await api.get<StoreOverview | StorePage>(`/admin/hardt-store/${resource}`, { params, signal });
  return response.data;
}
