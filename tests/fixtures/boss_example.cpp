#include "ScriptMgr.h"

enum Spells
{
    SPELL_SHADOW_BOLT           = 30686, // was 99999 in an older patch
    SPELL_SUMMON_FIENDISH_HOUND = 30707
    /* SPELL_UNUSED = 99999, */
};

struct boss_example : public BossAI
{
    void JustEngagedWith(Unit*) override { DoCastVictim(SPELL_SHADOW_BOLT); }
};

void AddSC_boss_example() { RegisterCreatureAI(boss_example); }
