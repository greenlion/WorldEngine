// UNTESTED sketch (UE 5.3+). See WEBuildingCollapse.h.
#include "WEBuildingCollapse.h"

#include "Dom/JsonObject.h"
#include "GeometryCollection/GeometryCollectionComponent.h"
#include "GeometryCollection/GeometryCollectionObject.h"
#include "GeometryCollection/GeometryCollectionClusteringUtility.h"
#include "GeometryCollection/GeometryCollectionEngineConversion.h"
#include "Misc/FileHelper.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "TimerManager.h"
#if WITH_EDITOR
#include "AssetRegistry/AssetRegistryModule.h"
#include "UObject/Package.h"
#endif

UWEBuildingCollapseComponent::UWEBuildingCollapseComponent() { PrimaryComponentTick.bCanEverTick = false; }

void UWEBuildingCollapseComponent::BeginPlay()
{
    Super::BeginPlay();
    GC = GetOwner()->FindComponentByClass<UGeometryCollectionComponent>();
    FString Text;
    if (!GC || !GC->GetRestCollection() || !FFileHelper::LoadFileToString(Text, *ManifestPath.FilePath)) return;
    TSharedPtr<FJsonObject> M;
    if (!FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(Text), M) || !M) return;

    // bone name -> transform index
    TMap<FName, int32> BoneIndex;
    const TManagedArray<FString>& Names = GC->GetRestCollection()->GetGeometryCollection()->BoneName;
    for (int32 i = 0; i < Names.Num(); ++i) BoneIndex.Add(FName(*Names[i]), i);

    for (const TSharedPtr<FJsonValue>& V : M->GetArrayField(TEXT("pieces")))
    {
        const TSharedPtr<FJsonObject> P = V->AsObject();
        FWEPiece& Piece = Pieces.AddDefaulted_GetRef();
        Piece.Name = FName(P->GetStringField(TEXT("name")));
        Piece.bAnchored = P->GetBoolField(TEXT("anchored"));
        Piece.MassKg = P->GetNumberField(TEXT("mass_kg"));
        Piece.CapacityN = P->GetNumberField(TEXT("capacity_N"));
        if (const int32* Idx = BoneIndex.Find(Piece.Name)) Piece.TransformIndex = *Idx;
        if (Piece.TransformIndex != INDEX_NONE) PieceByTransform.Add(Piece.TransformIndex, Pieces.Num() - 1);
    }
    TArray<float> Lowest; for (const TSharedPtr<FJsonValue>& V : M->GetArrayField(TEXT("pieces")))
        Lowest.Add(V->AsObject()->GetArrayField(TEXT("z"))[0]->AsNumber());
    for (int32 i = 0; i < Pieces.Num(); ++i) TopDown.Add(i);
    TopDown.Sort([&Lowest](int32 A, int32 B) { return Lowest[A] > Lowest[B]; });
    for (const TSharedPtr<FJsonValue>& V : M->GetArrayField(TEXT("edges")))
    {
        const TSharedPtr<FJsonObject> E = V->AsObject();
        int32 A = E->GetIntegerField(TEXT("a")), B = E->GetIntegerField(TEXT("b"));
        const bool bBearing = E->GetStringField(TEXT("kind")) == TEXT("bearing");
        if (Lowest[A] > Lowest[B]) Swap(A, B);                    // A is the lower one
        if (Lowest[A] < Lowest[B] - 1e-3f || bBearing)
        {
            Pieces[B].Below.Add(A);
            Pieces[B].BelowWeight.Add(E->GetNumberField(TEXT("area")) * (bBearing ? 1.f : .5f));
        }
    }

    // Damage thresholds per cluster level, anchors on the ground storey.
    TArray<float> Thresholds;
    for (const TSharedPtr<FJsonValue>& V : M->GetObjectField(TEXT("chaos"))->GetArrayField(TEXT("damage_threshold")))
        Thresholds.Add(V->AsNumber());
    GC->DamageThreshold = Thresholds;
    GC->bUseSizeSpecificDamageThreshold = false;
    GC->SetEnableDamageFromCollision(true);
    for (const FWEPiece& P : Pieces)
        if (P.bAnchored && P.TransformIndex != INDEX_NONE) GC->SetAnchoredByIndex(P.TransformIndex, true);

    GC->SetNotifyBreaks(true);
    GC->OnChaosBreakEvent.AddDynamic(this, &UWEBuildingCollapseComponent::OnBreak);
}

void UWEBuildingCollapseComponent::OnBreak(const FChaosBreakEvent& Event)
{
    if (const int32* P = PieceByTransform.Find(Event.Index)) Pieces[*P].bBroken = true;
    if (!GetWorld()->GetTimerManager().IsTimerActive(ResolveTimer))
        GetWorld()->GetTimerManager().SetTimer(ResolveTimer, this, &UWEBuildingCollapseComponent::ResolveLoads, ResolveDelay);
}

void UWEBuildingCollapseComponent::ResolveLoads()
{
    // Same top-down load path as osm_buildings/structure.py carried_loads(), over intact pieces.
    const float G = 9.81f;
    TArray<float> Load; Load.SetNumZeroed(Pieces.Num());
    for (int32 i = 0; i < Pieces.Num(); ++i) Load[i] = Pieces[i].bBroken ? 0.f : Pieces[i].MassKg * G;
    for (const int32 i : TopDown)
    {
        const FWEPiece& P = Pieces[i];
        if (P.bBroken || P.bAnchored) continue;
        float Total = 0.f;
        for (int32 k = 0; k < P.Below.Num(); ++k) if (!Pieces[P.Below[k]].bBroken) Total += P.BelowWeight[k];
        if (Total <= 0.f) continue;                                   // unsupported: Chaos connectivity drops it
        for (int32 k = 0; k < P.Below.Num(); ++k)
            if (!Pieces[P.Below[k]].bBroken) Load[P.Below[k]] += Load[i] * P.BelowWeight[k] / Total;
    }
    for (int32 i = 0; i < Pieces.Num(); ++i)
    {
        FWEPiece& P = Pieces[i];
        if (P.bBroken || P.TransformIndex == INDEX_NONE || Load[i] <= P.CapacityN) continue;
        // Overloaded: strain it past its threshold; its break event re-runs this solve (cascade).
        GC->ApplyExternalStrain(P.TransformIndex, FVector::ZeroVector, 0.f, 0, 1.f, OverloadStrain);
    }
}

UGeometryCollection* UWEBuildingLibrary::BuildGeometryCollection(const TArray<UStaticMesh*>& PieceMeshes,
    const TArray<int32>& PieceLevels, const FString& PackagePath, const FString& AssetName,
    const TArray<float>& DamageThresholds)
{
#if WITH_EDITOR
    UPackage* Pkg = CreatePackage(*(PackagePath / AssetName));
    Pkg->FullyLoad();
    // Re-running the import must reuse the existing asset: replacing it with NewObject leaves the old
    // object's initialised render data to be destroyed by GC, which asserts in 5.9.
    UGeometryCollection* GCAsset = FindObject<UGeometryCollection>(Pkg, *AssetName);
    if (GCAsset)
    {
        GCAsset->Modify();
        GCAsset->Reset();
    }
    else
    {
        GCAsset = NewObject<UGeometryCollection>(Pkg, FName(*AssetName), RF_Public | RF_Standalone | RF_Transactional);
    }
    for (UStaticMesh* Mesh : PieceMeshes)
    {
        TArray<UMaterialInterface*> Mats;
        for (const FStaticMaterial& SM : Mesh->GetStaticMaterials()) Mats.Add(SM.MaterialInterface);
        // Pieces are already in building-local space in the .glb, so identity transform.
        FGeometryCollectionEngineConversion::AppendStaticMesh(Mesh, Mats, FTransform::Identity, GCAsset,
            /*bReindexMaterials*/ false, /*bAddInternalMaterials*/ true, /*bSplitComponents*/ false,
            /*bSetInternalFromMaterialIndex*/ false);
    }
    // Cluster leaves: root -> one node per storey -> pieces.
    // CHECK: ClusterBonesUnderNewNode's signature differs between engine versions.
    FGeometryCollection* Coll = GCAsset->GetGeometryCollection().Get();
    TMap<int32, TArray<int32>> ByLevel;
    for (int32 i = 0; i < PieceLevels.Num(); ++i) ByLevel.FindOrAdd(PieceLevels[i]).Add(i);
    for (auto& KV : ByLevel)
        FGeometryCollectionClusteringUtility::ClusterBonesUnderNewNode(Coll, KV.Value[0], KV.Value, false);
    GCAsset->DamageThreshold = DamageThresholds;
    GCAsset->InitializeMaterials();
    GCAsset->RebuildRenderData();
    GCAsset->MarkPackageDirty();
    FAssetRegistryModule::AssetCreated(GCAsset);
    return GCAsset;
#else
    return nullptr;
#endif
}

UWEBuildingCollapseComponent* UWEBuildingLibrary::AddCollapseComponent(AActor* Actor, const FString& Manifest)
{
    if (!Actor) return nullptr;
    UWEBuildingCollapseComponent* C = NewObject<UWEBuildingCollapseComponent>(Actor, TEXT("Collapse"));
    C->ManifestPath.FilePath = Manifest;
    Actor->AddInstanceComponent(C);
    C->RegisterComponent();
    return C;
}
