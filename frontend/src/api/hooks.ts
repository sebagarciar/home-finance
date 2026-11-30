/**
 * TanStack Query hooks over the `api` client.
 *
 * `api/client.ts` stays the single fetch layer — these hooks only add caching,
 * deduplication, and shared loading/error state. Components never call `api.*`
 * for reads directly; they use these hooks so the same data fetched on two
 * surfaces (e.g. the summary bar + the dashboard) hits one shared cache entry.
 *
 * Mutations live with their callers; after a write they call
 * `queryClient.invalidateQueries({ queryKey: ... })` with the keys below.
 */
import { useQuery } from '@tanstack/react-query'
import { api } from './client'
import type { ForecastRequest, TxnType } from './client'

export const queryKeys = {
  spendingSummary: (params: SpendingParams = {}) => ['spending', 'summary', params] as const,
  spendingPace: (throughDay: number) => ['spending', 'pace', throughDay] as const,
  networthCurrent: () => ['networth', 'current'] as const,
  networthHistory: () => ['networth', 'history'] as const,
  holdings: () => ['holdings'] as const,
  trades: (holdingId: number) => ['trades', holdingId] as const,
  performance: () => ['performance'] as const,
  attention: () => ['attention'] as const,
  emailSyncStatus: () => ['import', 'emailStatus'] as const,
  bankSync: () => ['bank-sync'] as const,
  accounts: () => ['accounts'] as const,
  categories: () => ['categories'] as const,
  transactions: (params: TxnParams) => ['transactions', params] as const,
  forecast: (params: ForecastRequest) => ['forecast', params] as const,
  assumptions: () => ['assumptions'] as const,
  assumptionsDerived: () => ['assumptions', 'derived'] as const,
  riskProfile: () => ['portfolio', 'riskProfile'] as const,
  portfolioChecks: () => ['portfolio', 'checks'] as const,
}

interface SpendingParams {
  start?: string
  end?: string
  account_id?: number
}

export function useEmailSyncStatus() {
  return useQuery({
    queryKey: queryKeys.emailSyncStatus(),
    queryFn: () => api.import.emailStatus(),
    refetchInterval: 60_000,
  })
}

export function useBankSync() {
  return useQuery({
    queryKey: queryKeys.bankSync(),
    queryFn: () => api.bankSync.status(),
    refetchInterval: 60_000,
  })
}

export function useSpendingPace(throughDay: number) {
  return useQuery({
    queryKey: queryKeys.spendingPace(throughDay),
    queryFn: () => api.spending.pace(throughDay),
  })
}

export function useSpendingSummary(params: SpendingParams = {}) {
  return useQuery({
    queryKey: queryKeys.spendingSummary(params),
    queryFn: () => api.spending.summary(params),
  })
}

export function useNetworthCurrent() {
  return useQuery({
    queryKey: queryKeys.networthCurrent(),
    queryFn: () => api.networth.current(),
  })
}

export function useNetworthHistory() {
  return useQuery({
    queryKey: queryKeys.networthHistory(),
    queryFn: () => api.networth.history({}),
  })
}

export function useHoldings() {
  return useQuery({ queryKey: queryKeys.holdings(), queryFn: () => api.holdings.list() })
}

export function useTrades(holdingId: number) {
  return useQuery({
    queryKey: queryKeys.trades(holdingId),
    queryFn: () => api.trades.list(holdingId),
  })
}

export function usePerformance() {
  return useQuery({ queryKey: queryKeys.performance(), queryFn: () => api.performance() })
}

export function useAttention() {
  return useQuery({ queryKey: queryKeys.attention(), queryFn: () => api.attention.list() })
}

export function useAccounts() {
  return useQuery({ queryKey: queryKeys.accounts(), queryFn: () => api.accounts.list() })
}

export function useCategories() {
  return useQuery({ queryKey: queryKeys.categories(), queryFn: () => api.categories.list() })
}

export interface TxnParams {
  search?: string
  category?: string
  account_id?: number
  start?: string
  end?: string
  include_archived?: boolean
  limit?: number
}

export function useTransactions(params: TxnParams) {
  return useQuery({
    queryKey: queryKeys.transactions(params),
    queryFn: () =>
      api.transactions.list({
        search: params.search || undefined,
        category: params.category || undefined,
        account_id: params.account_id || undefined,
        start: params.start || undefined,
        end: params.end || undefined,
        include_archived: params.include_archived || undefined,
        limit: params.limit ?? 500,
      }),
    placeholderData: (prev) => prev, // keep previous rows visible while refetching on filter change
  })
}

export function useAssumptions() {
  return useQuery({ queryKey: queryKeys.assumptions(), queryFn: () => api.assumptions.get() })
}

export function useAssumptionsDerived() {
  return useQuery({ queryKey: queryKeys.assumptionsDerived(), queryFn: () => api.assumptions.derived() })
}

// Forecast is a POST but behaves like a read (pure function of the run inputs),
// so it lives in TanStack Query keyed on those inputs. A fixed seed keeps the
// bands visually stable across re-runs when only the target changes.
export function useForecast(params: ForecastRequest) {
  return useQuery({
    queryKey: queryKeys.forecast(params),
    queryFn: () => api.forecast.run(params),
    placeholderData: (prev) => prev, // keep bands on screen while a new run computes
  })
}

// ---- Portfolio checks ----
export function useRiskProfile() {
  return useQuery({ queryKey: queryKeys.riskProfile(), queryFn: () => api.portfolio.riskProfile() })
}

export function usePortfolioChecks() {
  return useQuery({ queryKey: queryKeys.portfolioChecks(), queryFn: () => api.portfolio.checks() })
}

// Re-exported for callers wiring mutations.
export type { TxnType }
