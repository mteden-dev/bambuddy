import { useQuery } from '@tanstack/react-query';
import { api, type QueueForecast } from '../api/client';

/** The query key the printer cards and the queue list share for GET /queue/forecast (fork). */
export const SHARED_FORECAST_KEY = ['queue', 'forecast', 'shared'] as const;

/**
 * The queue forecast as the printer cards read it (fork): where the timeline
 * has each job, and what a printer standing with a finished plate starts once
 * it is cleared (services/queue_forecast `on_clear`). One request serves every
 * card on the page; a failure (no right to read the queue) leaves it undefined
 * and the cards fall back to the queue order.
 */
export function useSharedQueueForecast(enabled: boolean): QueueForecast | undefined {
  const { data } = useQuery({
    queryKey: SHARED_FORECAST_KEY,
    queryFn: () => api.getQueueForecast(),
    refetchInterval: 30_000,
    staleTime: 15_000,
    retry: false,
    enabled,
  });
  return data;
}
