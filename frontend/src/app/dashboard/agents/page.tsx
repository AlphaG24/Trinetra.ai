'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { createClient } from '@/utils/supabase/client'
import { Bot, Plus, ChevronRight, Trash2 } from 'lucide-react'
import toast from 'react-hot-toast'
import { cleanAgentName } from '@/src/utils/formatAgentName'
import { PageHeaderSkeleton, CardGridSkeleton } from '@/src/components/ui/skeleton'
import { PlanValidityTimer } from '@/src/components/shared/PlanValidityTimer'

import { useAuth } from '@/src/components/providers/AuthProvider'

interface UserAgent {
  id: string
  agent_name: string
  agent_type: string
  status: string
  is_demo?: boolean
  vapi_agent_id: string
  created_at: string
}

export default function AgentsDashboardPage() {
  const router = useRouter()
  const { user: authUser, profile: authProfile, isLoading: authLoading } = useAuth()
  const [agents, setAgents] = useState<UserAgent[]>([])
  const [loading, setLoading] = useState(true)

  const getStatusStyle = (status: string) => {
    const s = status.toLowerCase()
    if (s === 'live' || s === 'active') return 'bg-emerald-500/15 border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
    if (s === 'beta') return 'bg-blue-500/15 border-blue-500/30 text-blue-600 dark:text-blue-400'
    if (s === 'in_development') return 'bg-amber-500/15 border-amber-500/30 text-amber-600 dark:text-amber-400'
    if (s === 'paused') return 'bg-red-500/15 border-red-500/30 text-red-650 dark:text-red-400'
    return 'bg-zinc-100 border-zinc-205 text-zinc-600 dark:bg-zinc-900 dark:border-zinc-800 dark:text-zinc-400'
  }

  const loadData = async () => {
    try {
      setLoading(true)
      // 1. Try fetching from resilient server endpoint
      const res = await fetch('/api/dashboard/agents')
      if (res.ok) {
        const json = await res.json()
        if (json.agents) {
          const mappedAgents = json.agents.map((agent: any) => {
            const rawName = agent.name || ''
            return {
              ...agent,
              agent_name: cleanAgentName(rawName),
              raw_name: rawName
            }
          })
          setAgents(mappedAgents)
          return
        }
      }

      // 2. Client fallback
      const supabase = createClient()
      const { data: { user } } = await supabase.auth.getUser()
      const effectiveUser = user || authUser
      if (!effectiveUser) {
        if (!authLoading) {
          console.warn('[Agents] No authenticated session found yet')
        }
        return
      }

      const { data: profile } = await supabase
        .from('profiles')
        .select('organization_id, role')
        .eq('id', effectiveUser.id)
        .maybeSingle()

      let clientQuery = supabase
        .from('agents')
        .select('*')
        .neq('status', 'deleted')
        .order('created_at', { ascending: false })

      if (profile?.organization_id) {
        clientQuery = clientQuery.or(`organization_id.eq.${profile.organization_id},user_id.eq.${effectiveUser.id}`)
      } else {
        clientQuery = clientQuery.eq('user_id', effectiveUser.id)
      }

      const { data: agentsData, error: agentsErr } = await clientQuery
      if (!agentsErr && agentsData) {
        const mappedAgents = agentsData.map((agent: any) => {
          const rawName = agent.name || ''
          return {
            ...agent,
            agent_name: cleanAgentName(rawName),
            raw_name: rawName
          }
        })
        setAgents(mappedAgents)
      }
    } catch (err: any) {
      console.error("Failed to load agents page data:", err)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    loadData()
  }, [authUser?.id])

  const handleDeleteAgent = async (e: React.MouseEvent, agentId: string) => {
    e.stopPropagation()
    if (!window.confirm("Are you sure you want to delete this agent? All logs and configurations will be permanently removed.")) {
      return
    }

    try {
      const res = await fetch(`/api/agents/${agentId}`, {
        method: 'DELETE'
      })

      if (!res.ok) {
        throw new Error(await res.text())
      }

      setAgents(prev => prev.filter(a => a.id !== agentId))
      toast.success("Agent deleted successfully.")
    } catch (err: any) {
      console.error(err)
      toast.error("Failed to delete agent: " + err.message)
    }
  }

  if (loading) {
    return (
      <div className="space-y-6 animate-pulse">
        <PageHeaderSkeleton />
        <CardGridSkeleton count={4} />
      </div>
    )
  }

  // Group Agents into Demo vs Deployed
  const isDemoAgent = (a: any) => {
    const planTier = a.config?.plan_tier || a.plan_tier;
    if (planTier && ['starter', 'professional', 'enterprise', 'outcome_based'].includes(planTier)) {
      return false;
    }
    return a.is_demo === true || a.agent_type === 'free_demo';
  }
  const demoAgents = agents.filter(isDemoAgent)
  const deployedAgents = agents.filter(a => !isDemoAgent(a))

  return (
    <div className="space-y-6 animate-in fade-in duration-300">
      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-4 border-b border-[var(--border)]">
        <div className="text-left">
          <h1 className="text-3xl font-bold tracking-tight text-[var(--heading)] font-display">
            AI Agents Workspace
          </h1>
          <p className="text-[var(--muted)] text-sm mt-1 font-sans">
            Build custom voice assistants or launch pre-configured workspace templates.
          </p>
        </div>

        <div className="flex items-center gap-3 shrink-0">
          <button
            onClick={() => router.push('/dashboard/marketplace')}
            className="px-4 py-2.5 rounded-xl text-xs font-bold bg-zinc-900 hover:bg-zinc-800 text-white dark:bg-white dark:hover:bg-zinc-100 dark:text-zinc-950 shadow-sm transition-all flex items-center gap-1.5 active:scale-[0.98] cursor-pointer"
          >
            <Plus className="w-4 h-4" /> Deploy Agent
          </button>
        </div>
      </div>

      {/* Content Rendering */}
      {agents.length === 0 ? (
        <div className="border border-dashed border-[var(--border)] rounded-2xl p-16 text-center max-w-xl mx-auto space-y-4 bg-[var(--card-bg)]">
          <div className="w-12 h-12 rounded-xl bg-[var(--background)] border border-[var(--border)] flex items-center justify-center text-[var(--muted)] mx-auto shadow-inner">
            <Bot className="w-6 h-6 animate-bounce" />
          </div>
          <div className="text-center">
            <h3 className="text-sm font-bold text-[var(--heading)] font-display">No custom agents</h3>
            <p className="text-xs text-[var(--body)] mt-1">You haven&apos;t provisioned any custom voice agents yet.</p>
          </div>
          <button
            onClick={() => router.push('/dashboard/marketplace')}
            className="px-4 py-2.5 rounded-xl text-xs font-bold bg-zinc-900 hover:bg-zinc-800 text-white dark:bg-white dark:hover:bg-zinc-100 dark:text-zinc-950 shadow-sm transition-all flex items-center gap-1.5 mx-auto active:scale-[0.98] cursor-pointer"
          >
            <Plus className="w-4 h-4" /> Deploy your first agent
          </button>
        </div>
      ) : (
        <div className="space-y-8">
          
          {/* Deployed Agents Section */}
          {deployedAgents.length > 0 && (
            <div className="space-y-4">
              <h2 className="text-sm font-bold font-montserrat uppercase tracking-wider text-[var(--muted)] text-left">Deployed Agents</h2>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {deployedAgents.map((agent) => {
                  const agentId = agent.vapi_agent_id || agent.id
                  return (
                    <div
                      key={agent.id}
                      onClick={() => router.push(`/dashboard/agents/${agentId}`)}
                      className="bg-[var(--card-bg)] border border-[var(--border)] rounded-2xl p-5 hover:bg-[var(--hover-bg)]/40 transition-all cursor-pointer group flex flex-col justify-between min-h-[140px] relative overflow-hidden shadow-md text-left"
                    >
                      <div className="flex items-start justify-between relative z-10">
                        <div>
                          <h3 className="font-bold text-[var(--heading)] font-display transition-colors">
                            {agent.agent_name}
                          </h3>
                          <p className="text-[10px] text-[var(--muted)] uppercase tracking-widest mt-0.5">{agent.agent_type} workflow</p>
                        </div>

                        <div className="flex items-center gap-2">
                          <span className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[9px] font-extrabold uppercase border ${getStatusStyle(agent.status)}`}>
                            {(agent.status.toLowerCase() === 'live' || agent.status.toLowerCase() === 'active') && (
                              <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                            )}
                            {agent.status.replace('_', ' ')}
                          </span>
                          <button
                            onClick={(e) => handleDeleteAgent(e, agent.id)}
                            className="p-1.5 rounded-lg border border-[var(--border)] bg-[var(--background)]/35 hover:border-red-500/30 hover:bg-red-500/10 text-zinc-500 hover:text-red-500 transition-all cursor-pointer relative z-20 shrink-0"
                            title="Delete Agent"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>

                      <div className="mt-3 pt-2.5 border-t border-[var(--border)] relative z-10 space-y-1.5">
                        {(() => {
                          const paidLimit = Number((agent as any).config?.minutes_limit || (agent as any).minutes_limit || authProfile?.paid_minutes_limit || 1000)
                          const paidUsed = Number((agent as any).minutes_used ?? authProfile?.paid_minutes_used ?? 0)
                          const hasPaidQuota = (paidLimit > paidUsed) || authProfile?.plan_tier === 'enterprise'
                          return (
                            <>
                              <PlanValidityTimer
                                createdAt={agent.created_at}
                                expiresAt={(agent as any).subscription_expires_at}
                                validityDays={(agent as any).validity_days || 30}
                                size="xs"
                                showProgress={true}
                                hasRemainingQuota={hasPaidQuota}
                              />
                              <div className="flex items-center justify-between text-[11px] font-mono text-[var(--muted)]">
                                <span>Used: <strong className="text-[var(--heading)] font-semibold">{paidUsed}m</strong> / {paidLimit}m</span>
                                <span className={paidLimit > paidUsed ? "text-emerald-500 font-semibold" : "text-amber-500 font-semibold"}>
                                  {Math.max(0, paidLimit - paidUsed)}m left
                                </span>
                              </div>
                            </>
                          )
                        })()}
                      </div>

                      <div className="flex items-center justify-between border-t border-[var(--border)] pt-3 mt-3 relative z-10">
                        <span className="text-[10px] text-[var(--muted)] font-mono">ID: {agentId.slice(0, 8)}...</span>
                        <ChevronRight className="w-4 h-4 text-[var(--muted)] group-hover:text-[var(--heading)] group-hover:translate-x-0.5 transition-all" />
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}

          {/* Demo Agents Section */}
          {demoAgents.length > 0 && (
            <div className="space-y-4">
              <h2 className="text-sm font-bold font-montserrat uppercase tracking-wider text-[var(--muted)] text-left">Demo Agents</h2>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {demoAgents.map((agent) => {
                  const agentId = agent.vapi_agent_id || agent.id
                  return (
                    <div
                      key={agent.id}
                      onClick={() => router.push(`/dashboard/agents/${agentId}`)}
                      className="bg-[var(--card-bg)] border border-[var(--border)] rounded-2xl p-5 hover:bg-[var(--hover-bg)]/40 transition-all cursor-pointer group flex flex-col justify-between min-h-[140px] relative overflow-hidden shadow-md text-left"
                    >
                      <div className="flex items-start justify-between relative z-10">
                        <div>
                          <h3 className="font-bold text-[var(--heading)] font-display transition-colors">
                            {agent.agent_name}
                          </h3>
                          <p className="text-[10px] text-[var(--muted)] uppercase tracking-widest mt-0.5">{agent.agent_type} workflow</p>
                        </div>

                        <div className="flex items-center gap-2">
                          <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[9px] font-extrabold uppercase border bg-amber-500/10 border-amber-500/20 text-amber-600 dark:text-amber-400">
                            <span className="w-1.5 h-1.5 rounded-full bg-amber-500" />
                            Demo
                          </span>
                          <button
                            onClick={(e) => handleDeleteAgent(e, agent.id)}
                            className="p-1.5 rounded-lg border border-[var(--border)] bg-[var(--background)]/35 hover:border-red-500/30 hover:bg-red-500/10 text-zinc-500 hover:text-red-500 transition-all cursor-pointer relative z-20 shrink-0"
                            title="Delete Agent"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>

                      <div className="mt-3 pt-2.5 border-t border-[var(--border)] relative z-10">
                        {(() => {
                          const limit = authProfile?.demo_minutes_limit ?? (agent as any).minutes_limit ?? 10
                          const used = authProfile?.demo_minutes_used ?? (agent as any).minutes_used ?? 0
                          const remaining = Math.max(0, limit - used)
                          return (
                            <PlanValidityTimer
                              createdAt={agent.created_at}
                              expiresAt={(agent as any).subscription_expires_at}
                              validityDays={(agent as any).validity_days || 30}
                              size="xs"
                              showProgress={true}
                              isDemo={true}
                              demoMinutesLeft={remaining}
                              demoMinutesLimit={limit}
                              hasRemainingQuota={remaining > 0}
                            />
                          )
                        })()}
                      </div>

                      <div className="flex items-center justify-between border-t border-[var(--border)] pt-3 mt-3 relative z-10">
                        <span className="text-[10px] text-[var(--muted)] font-mono">ID: {agentId.slice(0, 8)}...</span>
                        <ChevronRight className="w-4 h-4 text-[var(--muted)] group-hover:text-[var(--heading)] group-hover:translate-x-0.5 transition-all" />
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}

        </div>
      )}
    </div>
  )
}
