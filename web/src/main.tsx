import { createRoot } from 'react-dom/client'
import { App } from './review/App'
import { RuntimeProvider } from './review/runtime'
import { archiveContextAvailable, archiveContextMessage } from './review/api'
import { ViewportMessage } from './workbench/controls'
import './theme/tokens.css'
import './workbench/workbench.css'
import './review/review.css'
import './slice/slice.css'
import './parameters/parameters.css'
import './review/projects.css'

createRoot(document.getElementById('root')!).render(archiveContextAvailable() ? <RuntimeProvider><App/></RuntimeProvider> :
  <main className="workbench">
    <div className="workspace-error"><ViewportMessage title="工作台需要安全来源" detail={archiveContextMessage}/></div>
  </main>)
