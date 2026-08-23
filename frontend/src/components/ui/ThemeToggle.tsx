import React from 'react'
import { FiMoon, FiSun } from 'react-icons/fi'
import { useTranslation } from 'react-i18next'
import { useTheme } from '../../theme/ThemeContext'

const ThemeToggle: React.FC = () => {
  const { t } = useTranslation()
  const { theme, toggleTheme } = useTheme()
  const isDark = theme === 'dark'

  return (
    <button
      type="button"
      className="btn btn-link text-muted p-1 theme-toggle"
      onClick={toggleTheme}
      aria-label={t('topbar.toggleTheme')}
      aria-pressed={isDark}
      title={t('topbar.toggleTheme')}
      style={{ fontSize: '1.15rem', lineHeight: 1, display: 'inline-flex', alignItems: 'center' }}
    >
      {isDark ? <FiSun /> : <FiMoon />}
    </button>
  )
}

export default ThemeToggle
