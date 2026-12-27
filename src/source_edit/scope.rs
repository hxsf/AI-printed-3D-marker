//! One proposal on a frozen archive, explicitly accepted by one answer.
//! Model part numbers are resolved before the user sees the proposal.
use super::{Picks, Result, unresolved_pick};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct EditScope {
    pub parts: Vec<String>,
    pub add: Vec<String>,
}

#[derive(Serialize)]
pub(crate) struct PartScope {
    pub inventory: Vec<String>,
    pub edit: EditScope,
}

impl PartScope {
    pub(super) fn picked(inventory: &[String], part: String) -> Self {
        Self {
            inventory: inventory.to_vec(),
            edit: EditScope {
                parts: vec![part],
                add: vec![],
            },
        }
    }

    pub(crate) fn output(&self) -> impl Iterator<Item = &String> {
        self.inventory.iter().chain(&self.edit.add)
    }
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 100
        && name != "model"
        && !name.as_bytes()[0].is_ascii_digit()
        && name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
}

impl Picks {
    // Single-solid archives use the generic id "model". On promotion the
    // existing native tip becomes part 1, without changing that solid.
    fn inventory_for_scope(&self) -> Option<Vec<String>> {
        if self.multipart() {
            return Some(self.parts.clone());
        }
        let model = self.inspect_model(0);
        let tip = model["parts"][0]["final_object"].as_str()?;
        valid_name(tip).then(|| vec![tip.to_owned()])
    }

    pub(crate) fn allows_proposal(&self) -> bool {
        self.multipart() || self.inventory_for_scope().is_some()
    }

    pub(crate) fn approve(&self, edit: EditScope) -> Result<PartScope> {
        let inventory = self.inventory_for_scope().ok_or_else(unresolved_pick)?;
        let scope = PartScope { inventory, edit };
        let count = scope.inventory.len() + scope.edit.add.len();
        if !(2..=8).contains(&count)
            || (scope.edit.parts.is_empty() && scope.edit.add.is_empty())
            || (!self.multipart() && !scope.edit.parts.is_empty())
            || scope.edit.parts.len() > scope.inventory.len()
            || !scope.edit.parts.iter().all(|p| scope.inventory.contains(p))
            || scope.edit.parts.iter().collect::<BTreeSet<_>>().len() != scope.edit.parts.len()
            || !scope.output().all(|p| valid_name(p))
            || scope.output().collect::<BTreeSet<_>>().len() != count
        {
            return Err(unresolved_pick());
        }
        Ok(scope)
    }

    pub(crate) fn proposed_scope(
        &self,
        numbers: Vec<usize>,
        add: Vec<String>,
    ) -> Result<EditScope> {
        let parts = numbers
            .into_iter()
            .map(|n| self.parts.get(n.checked_sub(1)?).cloned())
            .collect::<Option<Vec<_>>>()
            .ok_or_else(unresolved_pick)?;
        Ok(self.approve(EditScope { parts, add })?.edit)
    }
}
