// UNTESTED module rules. Add "WEBuildings" to your .uproject Modules (Type: Runtime is fine;
// BuildGeometryCollection is wrapped in WITH_EDITOR).
using UnrealBuildTool;

public class WEBuildings : ModuleRules
{
    public WEBuildings(ReadOnlyTargetRules Target) : base(Target)
    {
        PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;
        PublicDependencyModuleNames.AddRange(new[] {
            "Core", "CoreUObject", "Engine", "Json", "JsonUtilities",
            "Chaos", "ChaosSolverEngine", "GeometryCollectionEngine", "GeometryCore", "FieldSystemEngine", "InputCore" });
        if (Target.bBuildEditor)
            PrivateDependencyModuleNames.AddRange(new[] { "UnrealEd", "AssetTools" });
    }
}
