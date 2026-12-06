struct npc_inline_only : public ScriptedAI
{
    void JustEngagedWith(Unit* who) override { DoCast(who, 12345); }
};
