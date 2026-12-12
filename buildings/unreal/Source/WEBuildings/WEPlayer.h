// Test player for WorldEngine levels: a free-flying camera that can blow holes in buildings.
#pragma once

#include "CoreMinimal.h"
#include "GameFramework/DefaultPawn.h"
#include "GameFramework/GameModeBase.h"
#include "WEPlayer.generated.h"

class UFieldSystemComponent;

/**
 * WASD + mouse to fly, E/Q (or Space/C) up/down, mouse wheel changes speed. No right button needed.
 * Left click: blast at the point under the crosshair (strain field that breaks Geometry Collection
 * clusters, plus an outward push). F: bigger blast.
 */
UCLASS()
class WEBUILDINGS_API AWEFlyPawn : public ADefaultPawn
{
    GENERATED_BODY()
public:
    AWEFlyPawn(const FObjectInitializer& ObjectInitializer);

    UPROPERTY(EditAnywhere, Category = "WorldEngine") float FlySpeed = 4000.f;        // cm/s
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float BlastRadius = 350.f;       // cm
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float BlastStrain = 5.0e6f;      // above every damage threshold
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float BlastPush = 2.0e6f;
    UPROPERTY(EditAnywhere, Category = "WorldEngine") float BlastRange = 50000.f;      // cm

protected:
    virtual void BeginPlay() override;
    virtual void SetupPlayerInputComponent(UInputComponent* PlayerInputComponent) override;
    void Fire() { Blast(1.f); }
    void FireBig() { Blast(3.f); }
    void Blast(float Scale);
    void SpeedUp();
    void SpeedDown();
    void ApplySpeed();

    UPROPERTY(VisibleAnywhere, Category = "WorldEngine") TObjectPtr<UFieldSystemComponent> Field;
};

UCLASS()
class WEBUILDINGS_API AWEGameMode : public AGameModeBase
{
    GENERATED_BODY()
public:
    AWEGameMode();
};
