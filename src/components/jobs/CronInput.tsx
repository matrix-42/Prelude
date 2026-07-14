'use client';

import React, { useEffect, useState } from 'react';
import { RelativeTime } from './RelativeTime';


export interface CronInputProps {
  /** Initial cron value. */
  value: string;
  onChange: (value: string) => void;
  /** Reflects whether the value is currently valid — drive Save buttons off this. */
  onValidityChange?: (valid: boolean) => void;
  placeholder?: string;
  /** Optional id; used for label association. */
  id?: string;
  className?: string;
}


interface PreviewResult {
  valid: boolean;
  next_fire?: string;
  next_fire_in_seconds?: number;
  description?: string;
  error?: string;
}


/** Debounced fetch /api/cron/preview. */
function useCronPreview(cron: string): { preview: PreviewResult | null; pending: boolean } {
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    if (!cron.trim()) {
      setPreview(null);
      setPending(false);
      return;
    }
    setPending(true);
    let cancelled = false;
    const handle = setTimeout(async () => {
      try {
        const resp = await fetch(
          `/api/cron/preview?cron=${encodeURIComponent(cron)}`,
        );
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const json = (await resp.json()) as PreviewResult;
        if (!cancelled) setPreview(json);
      } catch (e) {
        if (!cancelled) {
          setPreview({
            valid: false,
            error: e instanceof Error ? e.message : 'Unknown error',
          });
        }
      } finally {
        if (!cancelled) setPending(false);
      }
    }, 250);
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [cron]);

  return { preview, pending };
}


export function CronInput({
  value,
  onChange,
  onValidityChange,
  placeholder = '0 2 * * *',
  id,
  className = '',
}: CronInputProps) {
  const { preview, pending } = useCronPreview(value);

  // Notify parent when validity changes.
  useEffect(() => {
    if (preview === null) {
      // Empty input: parent decides — most callers treat empty as
      // invalid since a schedule needs a cron.
      onValidityChange?.(false);
      return;
    }
    onValidityChange?.(preview.valid);
  }, [preview, onValidityChange]);

  const isInvalid = preview !== null && !preview.valid;

  return (
    <div className={`space-y-1 ${className}`}>
      <input
        id={id}
        type="text"
        value={value}
        onChange={e => onChange(e.target.value)}
        placeholder={placeholder}
        data-testid="cron-input"
        data-valid={preview?.valid ?? null}
        aria-invalid={isInvalid}
        className={
          'w-full font-mono text-sm px-2 py-1 rounded border bg-transparent ' +
          (isInvalid
            ? 'border-[color:var(--danger)] focus:outline-[color:var(--danger)]'
            : 'border-[color:var(--border-default)] focus:outline-[color:var(--focus-ring)]')
        }
      />
      <div
        data-testid="cron-preview"
        className="text-xs text-[color:var(--text-muted)] min-h-[1.25em]"
      >
        {pending && '…'}
        {!pending && preview && preview.valid && (
          <>
            <span data-testid="cron-description">{preview.description}</span>
            {preview.next_fire && (
              <>
                {' · '}
                <span data-testid="cron-next-fire">
                  next fire <RelativeTime iso={preview.next_fire} />
                </span>
              </>
            )}
          </>
        )}
        {!pending && preview && !preview.valid && (
          <span data-testid="cron-error" className="text-[color:var(--danger-fg)]">
            {preview.error || 'invalid cron expression'}
          </span>
        )}
      </div>
    </div>
  );
}
