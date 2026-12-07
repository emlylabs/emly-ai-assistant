"use client";

import { ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, LlmModelOption, api } from "@/lib/api";

// Model field for the LLM config. Once an endpoint and a key are known it
// loads the endpoint's `/models` list and offers it as a dropdown. "Type a
// model name" falls back to free text for providers whose list is missing
// or incomplete.

const OTHER = "__other__";
const DEBOUNCE_MS = 700;

type Props = {
  slug: string;
  /** Current `llm.model`. */
  model: string;
  /** `llm.api_endpoint` from the editor (may be unsaved). Blank uses the live one. */
  endpoint: string;
  /** A key typed in the API key box but not saved yet. */
  keyDraft: string;
  /** The bot has a saved key (or `null` while unknown). */
  hasKey: boolean | null;
  /** The deployment has a default endpoint / key the bot falls back to. */
  hasDeploymentEndpoint: boolean;
  hasDeploymentKey: boolean;
  writable: boolean;
  onChange: (model: string | undefined) => void;
  /** Extra hints shown under the field. */
  children?: ReactNode;
};

export default function ModelPicker({
  slug,
  model,
  endpoint,
  keyDraft,
  hasKey,
  hasDeploymentEndpoint,
  hasDeploymentKey,
  writable,
  onChange,
  children,
}: Props) {
  const [models, setModels] = useState<LlmModelOption[] | null>(null);
  const [source, setSource] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [manual, setManual] = useState(false);
  const requestId = useRef(0);

  const haveEndpoint = endpoint.trim() !== "" || hasDeploymentEndpoint;
  const haveKey = keyDraft.trim() !== "" || Boolean(hasKey) || hasDeploymentKey;
  const canLoad = writable && haveEndpoint && haveKey;

  const load = useCallback(async () => {
    const id = ++requestId.current;
    setLoading(true);
    setError(null);
    try {
      const res = await api.listLlmModels(slug, {
        api_endpoint: endpoint.trim() || undefined,
        api_key: keyDraft.trim() || undefined,
      });
      if (id !== requestId.current) return;
      setModels(res.models);
      setSource(res.endpoint_host);
      if (res.models.length === 0) setError(`${res.endpoint_host} listed no models. Type the model name.`);
    } catch (err) {
      if (id !== requestId.current) return;
      setModels(null);
      setError(err instanceof ApiError || err instanceof Error ? err.message : "Could not load models");
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [slug, endpoint, keyDraft]);

  // Load on its own once an endpoint and a key are there, and again when
  // either changes (debounced so typing a key doesn't fire per keystroke).
  useEffect(() => {
    if (!canLoad) {
      requestId.current++;
      setModels(null);
      setLoading(false);
      return;
    }
    const timer = window.setTimeout(load, DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [canLoad, load]);

  const listed = models !== null && models.length > 0;
  const showSelect = listed && !manual;
  const inList = listed && models.some((m) => m.id === model);

  return (
    <div className="field">
      <label htmlFor="cfg-model">Model</label>
      {showSelect ? (
        <select
          id="cfg-model"
          value={model}
          disabled={!writable}
          onChange={(e) => {
            if (e.target.value === OTHER) {
              setManual(true);
              return;
            }
            onChange(e.target.value || undefined);
          }}
        >
          <option value="">Choose a model</option>
          {model && !inList && <option value={model}>{model} (not listed by this endpoint)</option>}
          {models.map((m) => (
            <option key={m.id} value={m.id}>
              {m.name ? `${m.name} — ${m.id}` : m.id}
            </option>
          ))}
          <option value={OTHER}>Type a model name…</option>
        </select>
      ) : (
        <input
          id="cfg-model"
          type="text"
          placeholder="e.g. gpt-4o-mini"
          value={model}
          onChange={(e) => onChange(e.target.value || undefined)}
          disabled={!writable}
        />
      )}
      <div className="row" style={{ alignItems: "center", gap: 8, marginTop: 6, flexWrap: "wrap" }}>
        <button
          type="button"
          className="ghost"
          onClick={load}
          disabled={!canLoad || loading}
          style={{ padding: "4px 10px", fontSize: 12 }}
        >
          {loading ? "Loading models…" : listed ? "Refresh models" : "Load models"}
        </button>
        {listed && manual && (
          <button
            type="button"
            className="ghost"
            onClick={() => setManual(false)}
            style={{ padding: "4px 10px", fontSize: 12 }}
          >
            Pick from the list
          </button>
        )}
        <span className={error ? "error" : "muted"} style={{ fontSize: 12 }}>
          {error
            ? error
            : listed
              ? `${models.length} model${models.length === 1 ? "" : "s"} from ${source}.`
              : !haveEndpoint
                ? "Enter the API endpoint to load its models."
                : !haveKey
                  ? "Enter an API key below to load this endpoint's models."
                  : ""}
        </span>
      </div>
      {children}
    </div>
  );
}
