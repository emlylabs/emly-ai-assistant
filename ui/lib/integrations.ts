// Helpers shared by the CRM and Helpdesk setup pages.

import { parseServerDate } from "@/lib/aggregations";

/** Zoho accounts servers, one per data center (integrations/common/zoho.py). */
export const ZOHO_AUTH_HOSTS = new Set([
  "accounts.zoho.com",
  "accounts.zoho.eu",
  "accounts.zoho.in",
  "accounts.zoho.com.au",
  "accounts.zoho.jp",
  "accounts.zohocloud.ca",
  "accounts.zoho.sa",
  "accounts.zoho.com.cn",
]);

/** True when `url` is https and its host is in `hosts`. Guards window.location.assign. */
export function isHttpsUrlOnHosts(url: string, hosts: Set<string>): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && hosts.has(parsed.hostname);
  } catch {
    return false;
  }
}

export function formatWhen(iso: string | null): string {
  if (!iso) return "";
  const date = parseServerDate(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}
