import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import StageLine from '../components/StageLine'

describe('StageLine', () => {
  it('shows a disabled chevron toggle when there is no history', () => {
    render(<StageLine message="Researching..." steps={[]} />)

    expect(screen.getByText('Researching')).toBeInTheDocument()
    const toggle = screen.getByRole('button')
    expect(toggle).toBeDisabled()
    expect(toggle.querySelector('.step-chevron')).not.toBeNull()
  })

  it('starts collapsed and reveals the history on click', () => {
    render(<StageLine message="Fetching source page..." steps={['Researching...', 'need the page first']} />)

    const toggle = screen.getByRole('button')
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle.querySelector('.step-chevron')).not.toBeNull()
    expect(screen.queryByText(/earlier/)).toBeNull()
    expect(screen.queryByText('need the page first')).toBeNull()

    fireEvent.click(toggle)

    expect(screen.getByRole('button')).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('need the page first')).toBeInTheDocument()
    expect(screen.queryByText(/earlier/)).toBeNull()
  })

  it('shows history in chronological order with dots on the newest entry', () => {
    const { container } = render(
      <StageLine message="Composing answer..." steps={['Researching...', 'old note', 'new note']} />,
    )

    fireEvent.click(screen.getByRole('button'))

    const itemEls = Array.from(container.querySelectorAll('.step-history-item'))
    const items = itemEls.map((el) => el.textContent)
    expect(items).toEqual(['Researching', 'old note', 'new note'])
    expect(itemEls[0].querySelector('.step-dots')).toBeNull()
    expect(itemEls[2].querySelector('.step-dots')).not.toBeNull()
  })
})
