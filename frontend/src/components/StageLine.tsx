import { useState } from 'react'

type Props = {
  message: string
  steps?: string[]
}

export default function StageLine({ message, steps }: Props) {
  const clean = String(message || 'Working').replace(/\.+\s*$/, '')
  const history = steps ?? []
  const [open, setOpen] = useState(false)
  const hasHistory = history.length > 0

  return (
    <div className="answer-block">
      <p className="thinking-line">
        <button
          type="button"
          className="step-toggle"
          disabled={!hasHistory}
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          <span className="thinking-dots">
            <span className="stage-label">{clean}</span>
          </span>
          <svg className="step-chevron" width="12" height="12" viewBox="0 0 10 10" aria-hidden="true">
            <path
              d="M2.5 3.5 L5 6.5 L7.5 3.5"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.4"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </button>
      </p>
      {open && hasHistory ? (
        <div className="step-history">
          {history.map((text, index) => {
            const stripped = text.replace(/\.+\s*$/, '')
            return (
              <p className="step-history-item" key={`${index}-${stripped.slice(0, 32)}`}>
                {stripped}
                {index === history.length - 1 ? <span className="step-dots" /> : null}
              </p>
            )
          })}
        </div>
      ) : null}
    </div>
  )
}
