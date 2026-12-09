import { Moon, Sun } from 'lucide-react'
import { IconButton } from '../workbench/controls'

export type Theme = 'light' | 'dark'

export function ThemeSwitch({ value, change }: { value: Theme; change: (theme: Theme) => void }) {
  return <div className="segments theme-switch" aria-label="主题">
    <IconButton label="亮色主题" aria-pressed={value === 'light'} onClick={() => change('light')}><Sun size={20}/></IconButton>
    <IconButton label="暗色主题" aria-pressed={value === 'dark'} onClick={() => change('dark')}><Moon size={19}/></IconButton>
  </div>
}
