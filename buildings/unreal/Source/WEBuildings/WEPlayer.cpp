#include "WEPlayer.h"

#include "DrawDebugHelpers.h"
#include "Engine/World.h"
#include "Field/FieldSystemComponent.h"
#include "GameFramework/FloatingPawnMovement.h"
#include "GameFramework/PlayerController.h"
#include "GameFramework/PlayerInput.h"
#include "Components/InputComponent.h"

AWEFlyPawn::AWEFlyPawn(const FObjectInitializer& ObjectInitializer) : Super(ObjectInitializer)
{
    Field = CreateDefaultSubobject<UFieldSystemComponent>(TEXT("Field"));
    Field->SetupAttachment(RootComponent);
    bAddDefaultMovementBindings = true;
}

void AWEFlyPawn::BeginPlay()
{
    Super::BeginPlay();
    ApplySpeed();
}

void AWEFlyPawn::SetupPlayerInputComponent(UInputComponent* PlayerInputComponent)
{
    static bool bMappingsAdded = false;
    if (!bMappingsAdded)
    {
        bMappingsAdded = true;
        UPlayerInput::AddEngineDefinedActionMapping(FInputActionKeyMapping("WE_Fire", EKeys::LeftMouseButton));
        UPlayerInput::AddEngineDefinedActionMapping(FInputActionKeyMapping("WE_FireBig", EKeys::F));
        UPlayerInput::AddEngineDefinedActionMapping(FInputActionKeyMapping("WE_SpeedUp", EKeys::MouseScrollUp));
        UPlayerInput::AddEngineDefinedActionMapping(FInputActionKeyMapping("WE_SpeedDown", EKeys::MouseScrollDown));
        UPlayerInput::AddEngineDefinedAxisMapping(FInputAxisKeyMapping("DefaultPawn_MoveUp", EKeys::SpaceBar, 1.f));
        UPlayerInput::AddEngineDefinedAxisMapping(FInputAxisKeyMapping("DefaultPawn_MoveUp", EKeys::C, -1.f));
    }
    Super::SetupPlayerInputComponent(PlayerInputComponent);
    PlayerInputComponent->BindAction("WE_Fire", IE_Pressed, this, &AWEFlyPawn::Fire);
    PlayerInputComponent->BindAction("WE_FireBig", IE_Pressed, this, &AWEFlyPawn::FireBig);
    PlayerInputComponent->BindAction("WE_SpeedUp", IE_Pressed, this, &AWEFlyPawn::SpeedUp);
    PlayerInputComponent->BindAction("WE_SpeedDown", IE_Pressed, this, &AWEFlyPawn::SpeedDown);
}

void AWEFlyPawn::SpeedUp() { FlySpeed = FMath::Min(FlySpeed * 1.5f, 100000.f); ApplySpeed(); }
void AWEFlyPawn::SpeedDown() { FlySpeed = FMath::Max(FlySpeed / 1.5f, 200.f); ApplySpeed(); }

void AWEFlyPawn::ApplySpeed()
{
    if (UFloatingPawnMovement* M = Cast<UFloatingPawnMovement>(GetMovementComponent()))
    {
        M->MaxSpeed = FlySpeed;
        M->Acceleration = FlySpeed * 4.f;
        M->Deceleration = FlySpeed * 8.f;
    }
}

void AWEFlyPawn::Blast(float Scale)
{
    APlayerController* PC = Cast<APlayerController>(GetController());
    if (!PC) return;
    FVector Eye; FRotator Rot;
    PC->GetPlayerViewPoint(Eye, Rot);
    FHitResult Hit;
    FCollisionQueryParams Params(SCENE_QUERY_STAT(WEBlast), true, this);
    if (!GetWorld()->LineTraceSingleByChannel(Hit, Eye, Eye + Rot.Vector() * BlastRange, ECC_Visibility, Params)) return;
    const FVector P = Hit.ImpactPoint;
    const float R = BlastRadius * Scale;
    Field->ApplyStrainField(true, P, R, BlastStrain * Scale, 3);
    Field->ApplyRadialVectorFalloffForce(true, P, R * 1.5f, BlastPush * Scale);
    DrawDebugSphere(GetWorld(), P, R, 16, FColor::Orange, false, 1.5f);
}

AWEGameMode::AWEGameMode()
{
    DefaultPawnClass = AWEFlyPawn::StaticClass();
}
