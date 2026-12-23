import { isHttpsUrl } from "./safety";

export const RUN_SPEND_CAP_USD = 0.25;
export const DAILY_SPEND_CAP_USD = 1.5;
export const GLOBAL_SPEND_CAP_USD = 10.0;
export const MAX_OUTPUT_TOKENS = 2500;
export const MAX_RULE_TEXT_BYTES = 25_600;
export const LIVE_ENGINE_VERSION = "2.239.23";

const DEFAULT_API_BASE_URL = "http://localhost:8000";
const DEFAULT_HELDOUT_URL =
  "https://source.example/flipcheck/tree/main/experiments/flipcheck-heldout";

export function getApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  const base = configured && configured.length > 0 ? configured : DEFAULT_API_BASE_URL;
  return base.replace(/\/+$/, "");
}

export function getHeldoutBenchmarkUrl(): string {
  const configured = process.env.NEXT_PUBLIC_HELDOUT_URL?.trim();
  if (configured && isHttpsUrl(configured)) {
    return configured;
  }
  return DEFAULT_HELDOUT_URL;
}
