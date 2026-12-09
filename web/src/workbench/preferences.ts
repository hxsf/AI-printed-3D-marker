import { useEffect, useState } from 'react'

export function usePreference<T>(name: string, defaultValue: T) {
  const key = `marker-workbench/${name}`
  const [value, setValue] = useState<T>(() => {
    try {
      const stored = localStorage.getItem(key)
      return stored === null ? defaultValue : JSON.parse(stored) as T
    } catch {
      return defaultValue
    }
  })

  useEffect(() => {
    try {
      localStorage.setItem(key, JSON.stringify(value))
    } catch {
      // The current tab remains usable with browser storage disabled.
    }
  }, [key, value])

  return [value, setValue] as const
}
