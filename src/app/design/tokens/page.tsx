'use client';

/**
 * Design-token sample sheet (Phase A, feat/sidebar-shell).
 * Renders every semantic token of the new design system exactly once,
 * light and dark. Dev-only reference surface — doubles as the visual
 * regression baseline for the reskin. Uses ONLY the new tokens; if
 * anything here needs a raw color, the token set is incomplete.
 */

const S = (v: string) => `var(--${v})`;

function Swatch({ name, text }: { name: string; text?: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
      <div
        style={{
          width: 36,
          height: 24,
          borderRadius: 6,
          background: S(name),
          border: `1px solid ${S('border-default')}`,
        }}
      />
      <code style={{ font: `12px ${'var(--font-code)'}`, color: text ? S(text) : S('text-muted') }}>
        --{name}
      </code>
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section style={{ marginBottom: 32 }}>
      <div
        style={{
          fontFamily: 'var(--font-code)',
          fontSize: 11,
          letterSpacing: '0.08em',
          textTransform: 'uppercase',
          color: 'var(--accent-fg)',
          marginBottom: 12,
        }}
      >
        {title}
      </div>
      {children}
    </section>
  );
}

export default function TokenSheet() {
  const row: React.CSSProperties = { display: 'flex', flexWrap: 'wrap', gap: 16 };
  return (
    /* The inset pane is overflow-hidden — this route owns its scroll. */
    <div
      className="min-h-0 flex-1 overflow-y-auto"
      style={{
        background: 'var(--canvas)',
        color: 'var(--text-default)',
        fontFamily: 'var(--font-ui)',
        padding: '32px 40px',
      }}
    >
      <header style={{ marginBottom: 28, display: 'flex', alignItems: 'baseline', gap: 12 }}>
        <span
          style={{
            fontFamily: 'var(--font-code)',
            fontWeight: 600,
            fontSize: 18,
            color: 'var(--accent-fg)',
          }}
        >
          Prelude
        </span>
        <span style={{ fontSize: 13, color: 'var(--text-muted)' }}>
          design tokens · lane A (cold) · Phase A sample sheet
        </span>
      </header>

      <Section title="Surfaces">
        <div style={row}>
          {['canvas', 'sidebar-bg', 'surface-1', 'surface-2', 'surface-3', 'surface-hover', 'surface-active'].map(
            (n) => (
              <Swatch key={n} name={n} />
            ),
          )}
        </div>
      </Section>

      <Section title="Borders / Text">
        <div style={row}>
          {['border-subtle', 'border-default', 'border-strong'].map((n) => (
            <Swatch key={n} name={n} />
          ))}
        </div>
        <div style={{ marginTop: 12, display: 'flex', gap: 24, alignItems: 'baseline' }}>
          <span style={{ color: 'var(--text-strong)', fontWeight: 600 }}>text-strong 16/600</span>
          <span style={{ color: 'var(--text-default)', fontSize: 14 }}>text-default 14/400</span>
          <span style={{ color: 'var(--text-muted)', fontSize: 12 }}>text-muted 12/400</span>
          <span style={{ color: 'var(--text-disabled)', fontSize: 12 }}>text-disabled</span>
        </div>
      </Section>

      <Section title="Accent (brand purple) + Status">
        <div style={row}>
          {['accent', 'accent-hover', 'accent-soft', 'accent-rail', 'focus-ring'].map((n) => (
            <Swatch key={n} name={n} />
          ))}
        </div>
        <div style={{ ...row, marginTop: 12 }}>
          {(['success', 'warning', 'danger', 'info'] as const).map((k) => (
            <span
              key={k}
              style={{
                fontSize: 12,
                fontWeight: 500,
                padding: '3px 10px',
                borderRadius: 999,
                color: `var(--${k}-fg)`,
                background: `var(--${k}-soft)`,
              }}
            >
              {k.toUpperCase()}
            </span>
          ))}
        </div>
      </Section>

      <Section title="Controls">
        <div style={{ ...row, alignItems: 'center' }}>
          <button
            style={{
              height: 36,
              padding: '0 16px',
              borderRadius: 8,
              border: 'none',
              background: 'var(--accent)',
              color: 'var(--on-accent)',
              fontWeight: 550,
              fontSize: 14,
              fontFamily: 'var(--font-ui)',
            }}
          >
            Generate context
          </button>
          <button
            style={{
              height: 36,
              padding: '0 16px',
              borderRadius: 8,
              border: `1px solid var(--border-default)`,
              background: 'var(--surface-1)',
              color: 'var(--text-default)',
              fontSize: 14,
              fontFamily: 'var(--font-ui)',
            }}
          >
            Cancel
          </button>
          <button
            style={{
              height: 36,
              padding: '0 12px',
              borderRadius: 8,
              border: 'none',
              background: 'transparent',
              color: 'var(--accent-fg)',
              fontSize: 14,
              fontFamily: 'var(--font-ui)',
            }}
          >
            Ghost action
          </button>
          <input
            placeholder="owner/repo or repository URL"
            style={{
              height: 36,
              width: 280,
              padding: '0 12px',
              borderRadius: 8,
              border: `1px solid var(--border-default)`,
              background: 'var(--surface-1)',
              color: 'var(--text-default)',
              fontSize: 14,
              fontFamily: 'var(--font-ui)',
              outline: 'none',
              boxShadow: `0 0 0 3px var(--accent-soft)`,
            }}
          />
        </div>
      </Section>

      <Section title="Signature — context rows (mono identity + active purple rail)">
        <div
          style={{
            width: 280,
            background: 'var(--sidebar-bg)',
            border: `1px solid var(--border-subtle)`,
            borderRadius: 10,
            padding: 6,
          }}
        >
          {[
            { repo: 'fortinac/fortinac-at', scope: 'v7.6.5 · assist-rs', active: true },
            { repo: 'matrix-42/prelude', scope: 'main', active: false },
            { repo: 'local/faqdemo', scope: 'main · docs', active: false },
          ].map((c) => (
            <div
              key={c.repo}
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: 2,
                padding: '8px 10px 8px 12px',
                borderRadius: 8,
                background: c.active ? 'var(--surface-active)' : 'transparent',
                borderLeft: c.active ? `2px solid var(--accent-rail)` : '2px solid transparent',
              }}
            >
              <span
                style={{
                  fontSize: 13,
                  fontWeight: c.active ? 600 : 450,
                  color: c.active ? 'var(--text-strong)' : 'var(--text-default)',
                }}
              >
                {c.repo}
              </span>
              <span style={{ fontFamily: 'var(--font-code)', fontSize: 11, color: 'var(--text-muted)' }}>
                {c.scope}
              </span>
            </div>
          ))}
        </div>
      </Section>

      <Section title="Table / code sample">
        <div
          style={{
            background: 'var(--surface-1)',
            border: `1px solid var(--border-subtle)`,
            borderRadius: 8,
            overflow: 'hidden',
            maxWidth: 640,
          }}
        >
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: '1fr 120px 100px',
              padding: '8px 12px',
              background: 'var(--surface-2)',
              fontSize: 11,
              letterSpacing: '0.04em',
              color: 'var(--text-muted)',
              borderBottom: `1px solid var(--border-subtle)`,
            }}
          >
            <span>JOB</span>
            <span>STATUS</span>
            <span>WHEN</span>
          </div>
          {[
            { id: 'wiki_generate · prelude', st: 'RUNNING', c: 'info', t: '2m ago' },
            { id: 'stale_update · fortinac', st: 'DONE', c: 'success', t: '1h ago' },
            { id: 'reconcile · faqdemo', st: 'RATE_LIMITED', c: 'warning', t: '3h ago' },
          ].map((r) => (
            <div
              key={r.id}
              style={{
                display: 'grid',
                gridTemplateColumns: '1fr 120px 100px',
                padding: '9px 12px',
                fontSize: 13,
                borderBottom: `1px solid var(--border-subtle)`,
                alignItems: 'center',
              }}
            >
              <span style={{ fontFamily: 'var(--font-code)', fontSize: 12 }}>{r.id}</span>
              <span style={{ color: `var(--${r.c}-fg)`, fontSize: 12, fontWeight: 500 }}>{r.st}</span>
              <span style={{ color: 'var(--text-muted)', fontSize: 12 }}>{r.t}</span>
            </div>
          ))}
          <pre
            style={{
              margin: 0,
              padding: '10px 12px',
              fontFamily: 'var(--font-code)',
              fontSize: 12,
              color: 'var(--text-default)',
              background: 'var(--surface-2)',
            }}
          >
            {'$ prelude generate --repo matrix-42/prelude --branch main'}
          </pre>
        </div>
      </Section>
    </div>
  );
}
