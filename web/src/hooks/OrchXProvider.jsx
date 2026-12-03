import { useOrchX } from './useOrchX'
import { OrchXContext } from './orchxContext'

export default function OrchXProvider({ children }) {
  const value = useOrchX()
  return <OrchXContext.Provider value={value}>{children}</OrchXContext.Provider>
}
