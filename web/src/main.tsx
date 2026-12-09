import { createRoot } from 'react-dom/client'
import { App } from './review/App'
import './theme/tokens.css'
import './workbench/workbench.css'
import './review/review.css'
import './slice/slice.css'
import './parameters/parameters.css'

createRoot(document.getElementById('root')!).render(<App/>)
