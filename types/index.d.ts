// vigil-cameras' own session values ($.state).

// camera id → the times (ms) its looks were admitted in the last hour: the look budget survives a reload
export type LookBudget = Record<string, number[]>

declare module 'claude-code' {
  interface PluginState {
    'vigil-cameras': { looks: LookBudget }
  }
}
