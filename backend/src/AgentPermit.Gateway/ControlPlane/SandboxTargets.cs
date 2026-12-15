using AgentPermit.Gateway.Adapters;
using AgentPermit.Gateway.Registry;

namespace AgentPermit.Gateway.ControlPlane;

/// <summary>
/// The sandbox connections a fresh gateway starts with. Every registered action names a target system, and
/// an allowed action can only run once something is connected for that target. While the Target System
/// Registry is still empty, each target the action catalogue names is connected to the SANDBOX adapter, so
/// every action runs end to end (recorded and receipted, no real system called) until an administrator
/// points the target at the real system under Connected systems.
/// </summary>
public static class SandboxTargets
{
    /// <summary>
    /// One sandbox connection for each target system that <paramref name="actions"/> name, leaving out the
    /// targets listed in <paramref name="except"/> (those connected some other way). No consequence tier is
    /// set: a sandbox calls nothing, so each action's own tier stays in force, and the risk classifier
    /// assigns the target's tier when an administrator saves it with a real connection.
    /// </summary>
    public static IReadOnlyList<TargetSystemRecord> For(
        IEnumerable<ActionDefinition> actions, IEnumerable<string>? except = null)
    {
        var skip = new HashSet<string>(except ?? Array.Empty<string>(), StringComparer.OrdinalIgnoreCase);
        return actions
            .Where(a => !string.IsNullOrWhiteSpace(a.TargetSystem) && !skip.Contains(a.TargetSystem))
            .GroupBy(a => a.TargetSystem, StringComparer.OrdinalIgnoreCase)
            .OrderBy(g => g.Key, StringComparer.OrdinalIgnoreCase)
            .Select(g => new TargetSystemRecord
            {
                TargetSystemCode = g.Key,
                DisplayName = $"{g.Key} (sandbox)",
                AdapterType = SandboxActionAdapter.Code,
                AuthMode = "Internal",
                AllowedActions = g.Select(a => a.ActionId).OrderBy(id => id, StringComparer.OrdinalIgnoreCase).ToArray(),
                Enabled = true
            })
            .ToList();
    }
}
