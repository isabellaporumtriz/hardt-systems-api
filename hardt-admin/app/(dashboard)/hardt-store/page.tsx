"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "@/components/providers/auth-provider";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { getHardtStore, type StoreResource, type StoreRow } from "./client";

const tabs = {
  overview: "Visão geral", orders: "Pedidos", payments: "Pagamentos", inventory: "Inventário",
  catalog: "Catálogo", reservations: "Reservas", "financial-events": "Eventos financeiros",
  customers: "Clientes", access: "Acessos empresariais",
} as const;
type Tab = keyof typeof tabs;
type Listing = Exclude<StoreResource, "overview">;
type Details = { resource: "orders" | "order-history" | "access-history"; id: string; label: string };

const columns: Record<Listing, [string, string][]> = {
  orders: [["order_number","Pedido"],["customer","Cliente"],["product","Produto"],["total_cents","Valor"],
    ["financial_status","Financeiro"],["status","Operacional"],["created_at","Criado em"]],
  payments: [["order_number","Pedido"],["provider","Provedor"],["payment_id","ID do pagamento"],
    ["amount_cents","Valor"],["status","Status"],["reconciliation","Conciliação"],["review_reason","Motivo"],
    ["observed_at","Atualização do provedor"]],
  catalog: [["name","Produto"],["slug","Código"],["price_cents","Preço"],["max_order_quantity","Limite por pedido"],["status","Status"]],
  reservations: [["product","Produto"],["order_id","Pedido"],["status","Status"],["expires_at","Vencimento"],["reconciliation","Conciliação"]],
  "financial-events": [["provider","Provedor"],["reference","Referência"],["event","Evento"],["order_id","Pedido"],["recorded_at","Horário"]],
  inventory: [["business_id","Business ID"],["business_name","Empresa"],["observed_capacity","Capacidade"],
    ["status","Status"],["authorization","Autorização"],["verified_at","Verificação"],["restriction","Restrição"]],
  customers: [["name","Nome"],["email","E-mail"],["order_count","Pedidos"]],
  access: [["business_id","Business ID"],["recipient","Destinatário"],["requested_scope","Escopo"],
    ["status","Status"],["accepted_at","Aceite"],["revoked_at","Revogação"],["created_at","Criada em"]],
  "order-history": [["event","Evento"],["recorded_at","Horário"]],
  "access-history": [["event","Evento"],["actor_id","Responsável"],["resulting_status","Estado resultante"],["recorded_at","Horário"]],
};

const labels: Record<string,string> = {
  identity_requires_review: "Identidade em revisão", operational_restriction: "Restrição operacional",
  authorization_expired: "Autorização expirada", offer_eligibility_restricted: "Critérios de oferta pendentes",
  approval_after_reservation: "Pagamento após a reserva", approval_without_reservation: "Pagamento sem reserva",
  multiple_approved_payments: "Múltiplos pagamentos aprovados", payment_requires_review: "Pagamento em revisão",
  reconciliation_amount_mismatch: "Divergência de valor na conciliação",
  reconciliation_currency_mismatch: "Divergência de moeda na conciliação",
  refunded: "Estornado", charged_back: "Chargeback", mercadopago: "Mercado Pago", asaas: "Asaas",
};

const money = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const formatMoney = (cents: string | number) => money.format(Number(cents) / 100);

function cell(key: string, value: StoreRow[string]) {
  if (value == null) return "—";
  if (key.endsWith("_cents")) return formatMoney(String(value));
  if (key.endsWith("_at")) return new Date(String(value)).toLocaleString("pt-BR");
  const label = labels[String(value)] ?? String(value);
  if (["status", "financial_status", "reconciliation", "authorization", "resulting_status"].includes(key)) {
    return <Badge variant="secondary">{label}</Badge>;
  }
  return label;
}

function ReadError({ retry }: { retry: () => void }) {
  return <Card><CardContent className="flex items-center justify-between gap-4" role="alert">
    <p>Não foi possível consultar a Hardt Store.</p>
    <Button variant="outline" onClick={retry}>Tentar novamente</Button>
  </CardContent></Card>;
}

function Overview({ userId }: { userId: string }) {
  const result = useQuery({
    queryKey: ["hardt-store", userId, "overview"],
    queryFn: ({ signal }) => getHardtStore("overview", {}, signal),
    retry: false,
    gcTime: 0,
  });
  if (result.isFetching) return <Skeleton className="h-48 w-full" aria-label="Carregando indicadores" />;
  if (result.isError || !result.data) return <ReadError retry={() => void result.refetch()} />;
  const overview = result.data;
  const metrics = [
    ["Faturamento confirmado", formatMoney(overview.confirmed_cents)],
    ["Pagamentos pendentes", overview.pending_payments],
    ["Pagamentos aprovados", overview.approved_payments],
    ["Estoque disponível", overview.available_assets],
    ["Estoque reservado", overview.reserved_assets],
    ["Ativos em revisão", overview.review_assets],
    ["Pendências de conciliação", overview.reconciliation_alerts],
    ["Pedidos com erro", overview.order_alerts],
    ["Acessos pendentes ou com falha", overview.access_alerts],
  ];
  return <>
    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
      {metrics.map(([label, value]) => <Card key={label}><CardHeader><CardTitle>{label}</CardTitle></CardHeader>
        <CardContent className="text-2xl font-semibold">{value}</CardContent></Card>)}
    </div>
    <Card>
      <CardHeader><CardTitle>Pedidos por status</CardTitle></CardHeader>
      <CardContent>{Object.entries(overview.orders_by_status).length ? (
        <dl className="grid gap-3 sm:grid-cols-2">{Object.entries(overview.orders_by_status).map(([status, count]) => (
          <div className="flex items-center justify-between gap-4" key={status}><dt>{status}</dt><dd>{count}</dd></div>
        ))}</dl>
      ) : <p className="text-muted-foreground">Nenhum pedido registrado.</p>}</CardContent>
    </Card>
  </>;
}

function Records({ userId, resource, details, onDetails }: {
  userId: string; resource: Listing; details?: Details; onDetails: (detail: Details) => void;
}) {
  const [page, setPage] = useState(1);
  const [filters, setFilters] = useState<Record<string,string>>({});
  const base = details ? { [resource === "orders" ? "customer" : "id"]: details.id } : {};
  const query = useQuery({
    queryKey: ["hardt-store", userId, resource, base, filters, page],
    queryFn: ({ signal }) => getHardtStore(resource, { ...base, ...filters, page, limit: 25 }, signal),
    retry: false, gcTime: 0,
  });
  const canOpen = !details && ["orders","customers","access"].includes(resource);
  const showStatus = ["orders","payments","inventory","access","catalog","reservations"].includes(resource);
  const showProvider = resource === "payments" || resource === "financial-events";
  const showReconciliation = resource === "payments" || resource === "reservations";
  const history = resource.endsWith("-history");
  const cells = columns[resource];

  return <Card>
    <CardHeader><CardTitle>{details?.label ?? tabs[resource as Tab]}</CardTitle></CardHeader>
    <CardContent className="space-y-4">
      {!history && <form className="flex flex-wrap items-end gap-3" onSubmit={event => {
        event.preventDefault();
        const entries = Array.from(new FormData(event.currentTarget), ([key, value]) => [key, String(value).trim()]);
        setFilters(Object.fromEntries(entries.filter(([, value]) => value)));
        setPage(1);
      }}>
        <label className="grid gap-1">Buscar<Input name="q" maxLength={120} /></label>
        {showStatus && <label className="grid gap-1">Status<Input name="status" maxLength={40} /></label>}
        {showProvider && <label className="grid gap-1">Provedor<select name="provider" className="h-8 rounded-md border bg-card px-2">
            <option value="">Todos</option><option value="asaas">Asaas</option><option value="mercadopago">Mercado Pago</option>
          </select></label>}
        {showReconciliation && <label className="grid gap-1">Conciliação<select name="reconciliation" className="h-8 rounded-md border bg-card px-2">
            <option value="">Todas</option><option value="REVIEW">Em revisão</option><option value="UNCERTAIN">Incerta</option>
          </select></label>}
        <Button type="submit" variant="outline">Filtrar</Button>
      </form>}
      {query.isFetching ? <Skeleton className="h-36 w-full" aria-label="Carregando registros" />
        : query.isError || !query.data ? <ReadError retry={() => void query.refetch()} />
        : <>
          {query.data.items.length === 0 ? <p className="text-muted-foreground">Nenhum registro encontrado.</p> : (
            <Table>
              <TableHeader><TableRow>{cells.map(([key,label]) => <TableHead key={key}>{label}</TableHead>)}
                {canOpen && <TableHead>Histórico</TableHead>}</TableRow></TableHeader>
              <TableBody>{query.data.items.map((row, index) => (
                <TableRow key={String(row.id ?? row.payment_id ?? row.attempt_id ?? index)}>
                  {cells.map(([key]) => <TableCell key={key}>{cell(key, row[key])}</TableCell>)}
                  {canOpen && <TableCell><Button variant="ghost" onClick={() => onDetails({
                    resource: resource === "customers" ? "orders" : resource === "access" ? "access-history" : "order-history",
                    id: String(row.id), label: `Histórico · ${row.order_number ?? row.business_id ?? row.name}`,
                  })}>Ver histórico</Button></TableCell>}
                </TableRow>
              ))}</TableBody>
            </Table>
          )}
          <div className="flex justify-end items-center gap-3">
            <Button variant="outline" disabled={page <= 1} onClick={() => setPage(page - 1)}>Anterior</Button>
            <span>Página {page}</span>
            <Button variant="outline" disabled={!query.data.has_more || page >= 1000} onClick={() => setPage(page + 1)}>Próxima</Button>
          </div>
        </>}
    </CardContent>
  </Card>;
}

export default function HardtStorePage() {
  const { user, isLoading } = useAuth();
  const [tab, setTab] = useState<Tab>("overview");
  const [details, setDetails] = useState<Details>();
  if (isLoading) return <Skeleton className="h-36 w-full" aria-label="Carregando sessão" />;
  if (!user?.is_admin) return <p role="status">Acesso restrito a administradores.</p>;

  return <div id="hardt-store" className="space-y-6">
    <h1 className="text-3xl font-semibold tracking-tight">Hardt Store</h1>
    <nav aria-label="Seções da Store" className="flex flex-wrap gap-2">
      {(Object.keys(tabs) as Tab[]).map(value => (
        <Button key={value} aria-pressed={tab === value} variant={tab === value ? "default" : "outline"} onClick={() => {
          setTab(value);
          setDetails(undefined);
        }}>{tabs[value]}</Button>
      ))}
    </nav>
    {details && <Button variant="outline" onClick={() => setDetails(undefined)}>Voltar para {tabs[tab]}</Button>}
    {tab === "overview" ? <Overview userId={user.id} />
      : <Records key={details?.id ?? tab} userId={user.id} resource={details?.resource ?? tab} details={details} onDetails={setDetails} />}
  </div>;
}
