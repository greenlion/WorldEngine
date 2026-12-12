// UNTESTED sketch (UE 5.3+). Written without an engine install: expect small API fixes.
#pragma once

#include "CoreMinimal.h"
#include "Components/ActorComponent.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "Chaos/ChaosGameplayEventDispatcher.h"
#include "WEBuildingCollapse.generated.h"

class UGeometryCollection;
class UGeometryCollectionComponent;
class UStaticMesh;

USTRUCT()
struct FWEPiece
{
    GENERATED_BODY()
    FName Name;
    int32 TransformIndex = INDEX_NONE;   // bone in the geometry collection
    bool bAnchored = false;
    bool bBroken = false;
    float MassKg = 0.f;
    float CapacityN = 0.f;
    TArray<int32> Below;                 // pieces this one rests on / hangs from
    TArray<float> BelowWeight;           // contact area share
};

/**
 * Red-Faction-style structural collapse on top of Chaos clustering.
 * Chaos already drops islands that lose every path to an anchored piece. This adds the
 * missing half: when supports break, the static load is re-routed through what is left, and
 * any piece now carrying more than its capacity gets strained until it breaks too, which
 * cascades (a storey buckles, the storeys above fall onto it, and so on).
 */
UCLASS(ClassGroup = (WorldEngine), meta = (BlueprintSpawnableComponent))
class WEBUILDINGS_API UWEBuildingCollapseComponent : public UActorComponent
{
    GENERATED_BODY()
public:
    UWEBuildingCollapseComponent();

    UPROPERTY(EditAnywhere, Category = "WorldEngine") FFilePath ManifestPath;
    /** Strain applied to an overloaded piece (should exceed its level's damage threshold). */
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float OverloadStrain = 1.0e6f;
    /** Seconds between a break and re-solving loads (lets debris settle, batches breaks). */
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float ResolveDelay = 0.15f;

protected:
    virtual void BeginPlay() override;
    UFUNCTION() void OnBreak(const FChaosBreakEvent& Event);
    void ResolveLoads();

    UPROPERTY() TObjectPtr<UGeometryCollectionComponent> GC;
    TArray<FWEPiece> Pieces;
    TMap<int32, int32> PieceByTransform;
    TArray<int32> TopDown;               // piece indices, highest base first
    FTimerHandle ResolveTimer;
};

UCLASS()
class WEBUILDINGS_API UWEBuildingLibrary : public UBlueprintFunctionLibrary
{
    GENERATED_BODY()
public:
    /** Editor only: append piece meshes into a new Geometry Collection, clustered by storey. */
    UFUNCTION(BlueprintCallable, Category = "WorldEngine")
    static UGeometryCollection* BuildGeometryCollection(const TArray<UStaticMesh*>& PieceMeshes,
        const TArray<int32>& PieceLevels, const FString& PackagePath, const FString& AssetName,
        const TArray<float>& DamageThresholds);

    UFUNCTION(BlueprintCallable, Category = "WorldEngine")
    static UWEBuildingCollapseComponent* AddCollapseComponent(AActor* Actor, const FString& Manifest);
};
