import { render, renderHook, screen, act } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ThemeProvider, useTheme } from './ThemeContext'

function matchMediaMock(matchesDark: boolean) {
  return vi.fn().mockImplementation((query: string) => ({
    matches: query.includes('dark') ? matchesDark : !matchesDark,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }))
}

describe('ThemeProvider', () => {
  beforeEach(() => {
    window.localStorage.clear()
    document.documentElement.removeAttribute('data-bs-theme')
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('defaults to the system theme when nothing is stored', () => {
    vi.stubGlobal('matchMedia', matchMediaMock(true))
    const { result } = renderHook(() => useTheme(), { wrapper: ThemeProvider })
    expect(result.current.theme).toBe('dark')
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('dark')
  })

  it('uses the stored preference over the system theme', () => {
    window.localStorage.setItem('sris-theme', 'light')
    vi.stubGlobal('matchMedia', matchMediaMock(true))
    const { result } = renderHook(() => useTheme(), { wrapper: ThemeProvider })
    expect(result.current.theme).toBe('light')
  })

  it('toggles themes, applies data-bs-theme and persists the choice', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('matchMedia', matchMediaMock(false))
    const { result } = renderHook(() => useTheme(), { wrapper: ThemeProvider })

    expect(result.current.theme).toBe('light')

    await act(async () => {
      await result.current.toggleTheme()
    })

    expect(result.current.theme).toBe('dark')
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('dark')
    expect(document.documentElement.style.colorScheme).toBe('dark')
    expect(window.localStorage.getItem('sris-theme')).toBe('dark')

    await act(async () => {
      await result.current.toggleTheme()
    })
    expect(window.localStorage.getItem('sris-theme')).toBe('light')
  })

  it('toggle button switches the document theme and announces state', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('matchMedia', matchMediaMock(false))
    const TestButton = () => {
      const { theme } = useTheme()
      return <span data-testid="current">{theme}</span>
    }
    const ToggleProbe = () => {
      const { toggleTheme } = useTheme()
      return <button onClick={toggleTheme}>switch</button>
    }
    render(
      <ThemeProvider>
        <TestButton />
        <ToggleProbe />
        <span>probe</span>
      </ThemeProvider>
    )

    expect(screen.getByTestId('current')).toHaveTextContent('light')
    await user.click(screen.getByRole('button', { name: 'switch' }))
    expect(screen.getByTestId('current')).toHaveTextContent('dark')
  })
})
