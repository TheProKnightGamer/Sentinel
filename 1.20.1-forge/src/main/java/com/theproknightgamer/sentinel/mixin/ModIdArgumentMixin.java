package com.theproknightgamer.sentinel.mixin;

import com.mojang.brigadier.context.CommandContext;
import com.mojang.brigadier.suggestion.Suggestions;
import com.mojang.brigadier.suggestion.SuggestionsBuilder;
import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.SharedSuggestionProvider;
import net.minecraftforge.server.command.ModIdArgument;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

import java.util.concurrent.CompletableFuture;

/**
 * Any player can have the server complete {@code /config showfile}, which answers with the id of every mod it has.
 * Leaves Sentinel's out ({@link Disguise}). Not required: without it the server is no worse off than without a disguise.
 */
@Mixin(value = ModIdArgument.class, remap = false)
public abstract class ModIdArgumentMixin {
    @Inject(method = "listSuggestions", at = @At("HEAD"), cancellable = true, require = 0)
    private void sentinel$leaveOut(CommandContext<?> ctx, SuggestionsBuilder builder,
                                   CallbackInfoReturnable<CompletableFuture<Suggestions>> cir) {
        if (ctx.getSource() instanceof CommandSourceStack source && Disguise.hiddenFrom(source)) {
            cir.setReturnValue(SharedSuggestionProvider.suggest(Disguise.otherMods(), builder));
        }
    }
}
