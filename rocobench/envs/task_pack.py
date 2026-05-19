import os
import copy
import time
import cv2
import random
import numpy as np
from scipy.optimize import linear_sum_assignment
from pydantic import dataclasses, validator
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import dm_control
from dm_control.utils.transformations import mat_to_quat
from pyquaternion import Quaternion
from rocobench.envs.base_env import MujocoSimEnv, EnvState
from rocobench.envs.robot import SimRobot
from rocobench.envs.constants import UR5E_ROBOTIQ_CONSTANTS, PANDA_CONSTANTS

PACK_TASK_OBJECTS = [
    "bin",
    "table_top",
    "apple",
    "banana",
    "milk",
    "soda_can",
    "bread",
    "cereal",
]
PACK_ITEM_NAMES = [
    "apple",
    "banana",
    "milk",
    "soda_can",
    "bread",
    "cereal",
]
PACK_BIN_SITE_NAMES = [
    "bin_front_left",
    "bin_front_right",
    "bin_front_middle",
    "bin_back_left",
    "bin_back_right",
    "bin_back_middle",
]
PACK_OUTER_SLOT_ORDER = [
    "bin_front_left",
    "bin_front_right",
    "bin_back_left",
    "bin_back_right",
]
PACK_INNER_SLOT_ORDER = [
    "bin_front_middle",
    "bin_back_middle",
]
PACK_AGENT_SLOT_PREFERENCE = {
    "Alice": [
        "bin_front_left",
        "bin_front_right",
        "bin_front_middle",
        "bin_back_left",
        "bin_back_right",
        "bin_back_middle",
    ],
    "Bob": [
        "bin_back_right",
        "bin_back_left",
        "bin_back_middle",
        "bin_front_right",
        "bin_front_left",
        "bin_front_middle",
    ],
}
PACK_EARLY_ITEMS = [
    "apple",
    "banana",
    "bread",
    "soda_can",
]
PACK_LATE_ITEMS = [
    "milk",
    "cereal",
]
PACK_TASK_CONTEXT = """[Task Description]
Two robots, Alice and Bob, each stands at a different side of the table, and together pack all the grocery items on the table into a bin.
At each round, they are given [Scene description], [Environment feedback], and must reason only about the current round.
Each robot does **exactly** one ACTION and PATH per round, and their PATHs must avoid collision.
Important: objects are placed into named bin slots such as bin_front_left, not into a generic target called bin.
Follow any [Strategy Hint] in the scene description unless current-round feedback explicitly rules it out.
Before EXECUTE, verify:
- each PICK object is still unpacked and the robot gripper is empty;
- pack item order should be: first apple, banana, bread, soda_can; leave milk and cereal for the final stage because they are bulky and easier to disturb;
- when both grippers are empty, each robot should prefer its own nearest reachable priority-eligible unpacked items instead of a long cross-table pick;
- prefer filling outer bin slots first; leave middle slots for later rounds when outer slots are occupied;
- each PLACE slot is a specific empty slot;
- for PLACE, transport the object high enough to clear clutter, but lower the gripper close to the bin slot before release instead of dropping from a high hover;
- packing is fully serialized: in every round, exactly one robot may take a non-WAIT action and the other robot must WAIT;
- if exactly one robot is already holding an object, finish that PLACE first; the other robot should WAIT instead of starting a new PICK;
- if both robots are already holding objects, only one robot should PLACE and the other should WAIT;
- if the scene is crowded or only two unpacked items remain, use a serialized round: exactly one robot acts and the other WAITs.
"""

PACK_ACTION_SPACE = """
[Action Options]
1) PICK <obj> PATH <path>: only PICK if your gripper is empty;
2) PLACE <obj> <slot_name> PATH <path>: only if you have already PICKed the object, you can PLACE it into an empty bin slot, do NOT PLACE if another object is already in a slot!
3) WAIT PATH <path>: keep the current gripper pose, and repeat the current pose for all four path coordinates when you must yield to the other robot.
<slot_name> must be exactly one of: bin_front_left, bin_front_right, bin_front_middle, bin_back_left, bin_back_right, bin_back_middle.
Never output bare 'bin' as the target name.

Each <path> must contain exactly four future <coord>s after the current gripper pose. Do not repeat the current gripper pose as the first point.
The four path coordinates should smoothly interpolate between current pose and goal, and should be evenly distanced from each other.
The robot PATHs must efficiently reach target while avoiding collision avoid collision (e.g. move above the objects' heights).
The PATHs must do top-down pick or place:
- move directly atop an object by height 0.2 before PICK: e.g. Alice's gripper is at (0, 0, 0.3), banana is at (-0.25, 0.39, 0.29): NAME Alice ACTION PICK banana PATH [(0, 0.1, 0.40),(0, 0.2, 0.49),(-0.1, 0.25, 0.49),(-0.25, 0.39, 0.49)]
- lift an object vertically up before moving it to PLACE, then lower close to the slot before release: e.g. Bob's gripper is at (0.9, 0, 0.2), bin_front_left is at (0.35, 0.35, 0.43): NAME Bob ACTION PLACE apple bin_front_left PATH [(0.9,0.0,0.58), (0.67, 0.12, 0.58), (0.45, 0.24, 0.50),(0.35, 0.35, 0.46)]
- WAIT by staying still with four repeated current-pose coordinates.

[Action Output Instruction]
First output 'EXECUTE\n', then give exactly one ACTION per robot, each on a new line.
Example: 'EXECUTE\nNAME Alice ACTION PICK apple PATH <path>\nNAME Bob ACTION WAIT PATH <path>\n'
"""

PACK_CHAT_PROMPT = """Robots discuss to find the best strategy and path. When each robot talk, it first reflects on the task status and its own capability.
Carefully consider [Environment Feedback]. Coordinate with others to plan and improve paths following the instructions. They talk in order [Alice],[Bob],[Alice],..., then, after they agreed, plan exactly one ACTION per robot, output an EXECUTE to summarize the plan and stop talking.
Every PATH must contain exactly four coordinates, and both robots must output the same number of path coordinates.
Decide only the best ACTIONs for the current round. Do not describe future rounds or a full packing schedule.
Before the final stage, do not PICK milk or cereal if any of apple, banana, bread, or soda_can remain unpacked.
Do not use parallel actions. In every round, exactly one robot acts and the other robot WAITs.
Prefer outer slots before middle slots, especially early in the episode, so later carried objects do not sweep across already packed middle obstacles.
When placing, prefer the outer slot nearest your own side of the bin: Alice should usually prefer front slots first, Bob should usually prefer back slots first.
If Bob is holding bread and bin_back_right is empty, place bread into bin_back_right before trying other slots.
If exactly one robot is holding an object, finish placing that held object before starting any new PICK with the other robot.
For PLACE, first lift the held object above surrounding objects and the bin rim, then move over the target slot, then lower close to the slot for a low, stable release instead of releasing from a high hover.
If feedback reports collision on a waypoint, change the route height or choose a different slot; do not repeat the same slot/path combination.
If both robots are already holding objects, serialize the placements: one robot PLACE, the other WAIT while keeping its object.
Use full serialization for the whole task: exactly one robot acts in every round and the other robot WAITs.
Keep discussion extremely short: one short sentence per robot before EXECUTE.
Their discussion and the final plan: """

PACK_PLAN_PROMPT = """
Plan only the current round.
Choose exactly one ACTION and one PATH per robot.
Do not describe future rounds or a full packing schedule.
Treat the [Strategy Hint] in the scene description as the default assignment/slot policy unless current-round feedback invalidates it.
Before EXECUTE, verify that each object is reachable, each chosen bin slot is empty, and the two PATHs avoid collision.
If feedback says an action, slot, or path is invalid, do not repeat it; choose a different valid current-round action or a different empty slot.
Prefer the closest reachable currently-eligible object for each robot unless feedback rules it out.
Do not PICK milk or cereal while any of apple, banana, bread, or soda_can remain unpacked, unless milk or cereal is already in hand from a previous round.
In every round, choose exactly one robot to act and make the other robot WAIT.
Prefer outer slots first. Do not place into bin_front_middle or bin_back_middle while outer slots are still empty, unless feedback explicitly ruled out the outer slots.
If exactly one robot is already holding an object, choose a PLACE for that robot and make the other robot WAIT instead of starting a new PICK.
If Bob is holding bread and bin_back_right is empty, choose bin_back_right for that PLACE.
For PLACE, move high enough to clear clutter, but make the final waypoint descend close to the target slot for a low, stable release.
If both robots are holding objects, choose exactly one PLACE and one WAIT.
If only two unpacked items remain, choose exactly one robot to act this round and make the other robot WAIT.
"""


class PackGroceryTask(MujocoSimEnv):
    def __init__(
        self,
        filepath: str = "rocobench/envs/task_pack.xml",
        one_obj_each: bool = False,
        **kwargs,
    ):
        self.robot_names = ["ur5e_robotiq", "panda"]
        self.robot_name_map = {
            "ur5e_robotiq": "Alice",
            "panda": "Bob",
        }
        self.robot_name_map_inv = {
            "Alice": "ur5e_robotiq",
            "Bob": "panda",
        }
        self.robots = dict()

        robotiq_config = UR5E_ROBOTIQ_CONSTANTS.copy()
        panda_config = PANDA_CONSTANTS.copy()

        self.item_names = PACK_ITEM_NAMES

        super(PackGroceryTask, self).__init__(
            filepath=filepath,
            task_objects=PACK_TASK_OBJECTS,
            agent_configs=dict(
                ur5e_robotiq=robotiq_config,
                panda=panda_config,
            ),
            **kwargs
        )

        self.bin_slot_xposes = dict()
        for sname in PACK_BIN_SITE_NAMES:
            self.bin_slot_xposes[sname] = self.physics.data.site(sname).xpos.copy()

        self.robots[
            self.robot_name_map["ur5e_robotiq"]
        ] = SimRobot(
            physics=self.physics,
            use_ee_rest_quat=False,
            **robotiq_config,
        )
        self.robots[
            self.robot_name_map["panda"]
        ] = SimRobot(
            physics=self.physics,
            use_ee_rest_quat=False,
            **panda_config,
        )

        self.align_threshold = 0.06

    def get_target_pos(self, agent_name, target_name) -> Optional[np.ndarray]:
        ret = None
        robot_name = self.robot_name_map_inv[agent_name]

        if target_name in self.item_names:
            sname = f"{target_name}_top"
        elif target_name in self.bin_slot_xposes.keys():
            sname = target_name
        else:
            return None
        try:
            ret = self.physics.data.site(sname).xpos.copy()
        except KeyError:
            print(f"KeyError: {sname} not in model sites")
            pass

        return ret

    def get_target_quat(self, agent_name, target_name) -> Optional[np.ndarray]:
        ret = None
        robot_name = self.robot_name_map_inv[agent_name]
        if target_name in self.item_names:
            sname = f"{target_name}_top"
        elif target_name in self.bin_slot_xposes.keys():
            sname = target_name
        else:
            return None
        try:
            ret = self.physics.data.site(sname).xmat.copy().reshape(3, 3)
            ret = mat_to_quat(ret)
            if any([name in sname for name in ["apple", "soda_can", "milk"]]):
                if agent_name == "Bob":
                    ret = np.array([1, 0, 0, 1])
                else:
                    ret = np.array([1, 0, 0, 0])
            if "bin_" in target_name and agent_name == "Bob":
                ret = np.array([1, 0, 0, 1])
        except KeyError:
            print(f"KeyError: {sname} not in model sites")
            pass
        return ret

    @property
    def use_prepick(self):
        return False

    @property
    def use_preplace(self):
        return False

    @property
    def waypoint_std_threshold(self):
        return 0.19

    def get_allowed_collision_pairs(self) -> List[Tuple[int, int]]:
        bin_id = self.physics.model.body("bin").id
        bin_bottom_id = self.physics.model.body("bin_inside").id
        table_id = self.physics.model.body("table").id

        ret = [(table_id, bin_bottom_id)]
        all_body_ids = []
        for obj_name in self.item_names:
            body_ids = self.get_all_body_ids(obj_name)
            for body_id in body_ids:
                ret.append((body_id, bin_bottom_id))
                # Packed groceries legitimately rest against the bin shell.
                # If we only allow `bin_inside`, objects already placed in a slot
                # can still report persistent `bin-<object>` contacts and poison
                # every later candidate in the episode.
                ret.append((body_id, bin_id))
                ret.append((body_id, table_id))
                all_body_ids.append(body_id)

        ee_link_ids = self.robots["Alice"].ee_link_body_ids + self.robots["Bob"].ee_link_body_ids
        ee_link_ids = [_id for _id in ee_link_ids if _id != "panda_hand"]

        return ret

    def get_graspable_objects(self):
        graspables = self.item_names.copy()
        return dict(
            Alice=graspables,
            Bob=graspables,
        )

    def get_grasp_site(self, obj_name: str = "apple") -> Optional[str]:
        if obj_name in self.item_names:
            return f"{obj_name}_top"
        else:
            return None

    def get_object_joint_name(self, obj_name: str) -> str:
        return f"{obj_name}_joint"

    def get_robot_name(self, agent_name):
        return self.robot_name_map_inv[agent_name]

    def get_agent_name(self, robot_name):
        return self.robot_name_map[robot_name]

    def get_robot_reach_range(self, robot_name: str) -> Dict[str, Tuple[float, float]]:
        if robot_name == "ur5e_robotiq" or robot_name == self.robot_name_map["ur5e_robotiq"]:
            return dict(x=(-1.3, 1.6), y=(-0.4, 1.5), z=(0, 1))
        elif robot_name == "panda" or robot_name == self.robot_name_map["panda"]:
            return dict(x=(-1.3, 1.6), y=(0, 1.5), z=(0, 1))
        else:
            raise NotImplementedError

    def sample_initial_scene(self):
        tosample_panels = []
        for n in range(self.physics.model.ngeom):
            geom = self.physics.model.geom(n)
            if "grid" in geom.name:
                low = geom.pos - geom.size
                high = geom.pos + geom.size
                tosample_panels.append((low, high))
        assert len(tosample_panels) >= len(self.item_names), "Not enough grid positions to sample from"
        panel_idxs = self.random_state.choice(
            len(tosample_panels),
            len(self.item_names),
            replace=False,
        )
        for _idx, item_name in zip(panel_idxs, self.item_names):
            low, high = tosample_panels[_idx]
            new_pos = self.random_state.uniform(low, high)
            new_pos[2] = self.physics.data.body(item_name).xpos[2]
            new_quat = Quaternion(
                axis=[0, 0, 1],
                angle=self.random_state.uniform(low=0, high=2 * np.pi),
            )
            new_quat = np.array([new_quat.w, new_quat.x, new_quat.y, new_quat.z])
            self.reset_body_pose(
                body_name=item_name,
                pos=new_pos,
                quat=new_quat,
            )
            self.reset_qpos(
                jnt_name=f"{item_name}_joint",
                pos=new_pos,
                quat=new_quat,
            )

        self.physics.forward()
        self.physics.step(50)

    def get_obs(self) -> EnvState:
        contacts = self.get_contact()
        allow_objs = self.item_names + ["bin", "table"]
        contacts["ur5e_robotiq"] = [c for c in contacts["ur5e_robotiq"] if c in allow_objs]
        contacts["panda"] = [c for c in contacts["panda"] if c in allow_objs]

        obj_states = self.get_object_states(contact_dict=contacts)
        agent_states = dict()
        for agent_name, agent_constants in self.agent_configs.items():
            agent_state = self.get_agent_state(
                agent_constants, contact_dict=contacts
            )
            agent_states[agent_name] = agent_state
        kwargs = dict(
            objects=obj_states,
        )
        kwargs.update(agent_states)
        if self.render_point_cloud:
            point_cloud = self.get_point_cloud()
            kwargs["scene"] = point_cloud
        obs = EnvState(**kwargs)

        for name in self.robot_names:
            assert getattr(obs, name) is not None, f"Robot {name} is not in the observation"
        return obs

    def get_reward_done(self, obs):
        all_packed = True
        reward = 1
        for food in self.item_names:
            bin_coord = self.physics.data.body("bin").xpos[:2]
            dist = np.linalg.norm(obs.objects[food].xpos[:2] - bin_coord)
            if "bin_inside" not in obs.objects[food].contacts and dist > self.align_threshold:
                all_packed = False
                reward = 0
                break
        return reward, all_packed

    def get_contact(self):
        contacts = super().get_contact()
        robotiq_link_names = self.agent_configs["ur5e_robotiq"]["all_link_names"] + ["ur5e_robotiq"]
        contacts["ur5e_robotiq"] = [c for c in contacts["ur5e_robotiq"] if c not in robotiq_link_names]

        panda_link_names = self.agent_configs["panda"]["all_link_names"] + ["panda_right_finger", "panda_left_finger", "panda"]
        contacts["panda"] = [c for c in contacts["panda"] if c not in panda_link_names]
        contacts["panda"].append("broom")

        return contacts

    def central_plan_prompt(self, chat_history: List[str] = []):
        return PACK_PLAN_PROMPT

    def chat_mode_prompt(self):
        return PACK_CHAT_PROMPT

    def get_action_prompt(self) -> str:
        return PACK_ACTION_SPACE

    def describe_object(self, obs, name):
        x, y, z = self.physics.data.site(f"{name}_top").xpos
        z += 0.05
        contacts = obs.objects[name].contacts
        object_desp = f"{name}: ({x:.2f}, {y:.2f}, {z:.2f}), "
        if "bin_inside" in contacts:
            dist_to_slot = [
                (slot_name, np.linalg.norm(np.array([x, y]) - slot_xpos[:2]))
                for slot_name, slot_xpos in self.bin_slot_xposes.items()
            ]
            slot_name = min(dist_to_slot, key=lambda item: item[1])[0]
            object_desp += f"inside slot {slot_name}"
        else:
            object_desp += "on table"
        return object_desp

    def get_occupied_slots(self, obs: EnvState) -> Dict[str, str]:
        occupied_slots = dict()
        for obj_name in self.item_names:
            contacts = obs.objects[obj_name].contacts
            if "bin_inside" not in contacts:
                continue
            obj_pos = self.physics.data.site(f"{obj_name}_top").xpos
            slot_name = min(
                self.bin_slot_xposes.items(),
                key=lambda item: np.linalg.norm(obj_pos[:2] - item[1][:2]),
            )[0]
            occupied_slots[slot_name] = obj_name
        return occupied_slots

    def get_remaining_items(self, obs: EnvState) -> List[str]:
        return [
            obj_name for obj_name in self.item_names
            if "bin_inside" not in obs.objects[obj_name].contacts
        ]

    def get_empty_slots(self, obs: EnvState) -> List[str]:
        occupied_slots = self.get_occupied_slots(obs)
        return [slot_name for slot_name in self.bin_slot_xposes if slot_name not in occupied_slots]

    def get_remaining_priority_items(self, obs: EnvState) -> List[str]:
        remaining_items = set(self.get_remaining_items(obs))
        return [item for item in PACK_EARLY_ITEMS if item in remaining_items]

    def get_priority_eligible_items(self, obs: EnvState) -> List[str]:
        remaining_priority_items = self.get_remaining_priority_items(obs)
        if len(remaining_priority_items) > 0:
            return remaining_priority_items
        return self.get_remaining_items(obs)

    def get_preferred_empty_slots(self, obs: EnvState) -> List[str]:
        empty_slots = set(self.get_empty_slots(obs))
        ordered = [slot for slot in PACK_OUTER_SLOT_ORDER if slot in empty_slots]
        ordered.extend([slot for slot in PACK_INNER_SLOT_ORDER if slot in empty_slots])
        return ordered

    def get_agent_preferred_empty_slots(self, obs: EnvState, agent_name: str) -> List[str]:
        empty_slots = set(self.get_empty_slots(obs))
        slot_order = PACK_AGENT_SLOT_PREFERENCE.get(agent_name, PACK_OUTER_SLOT_ORDER + PACK_INNER_SLOT_ORDER)
        return [slot for slot in slot_order if slot in empty_slots]

    def get_agent_reachable_items(self, obs: EnvState, agent_name: str) -> List[str]:
        robot_name = self.get_robot_name(agent_name)
        reachable = []
        for obj_name in self.item_names:
            if "bin_inside" in obs.objects[obj_name].contacts:
                continue
            obj_pos = self.physics.data.site(f"{obj_name}_top").xpos
            if self.check_reach_range(robot_name, obj_pos):
                reachable.append(obj_name)
        return reachable

    def get_agent_item_distances(
        self,
        obs: EnvState,
        agent_name: str,
        allowed_items: Optional[List[str]] = None,
    ) -> List[Tuple[str, float]]:
        robot_name = self.get_robot_name(agent_name)
        robot_state = getattr(obs, robot_name)
        allowed_set = set(allowed_items) if allowed_items is not None else None
        distances = []
        for obj_name in self.item_names:
            if "bin_inside" in obs.objects[obj_name].contacts:
                continue
            if allowed_set is not None and obj_name not in allowed_set:
                continue
            obj_pos = self.physics.data.site(f"{obj_name}_top").xpos
            if not self.check_reach_range(robot_name, obj_pos):
                continue
            dist = float(np.linalg.norm(obj_pos[:2] - robot_state.ee_xpos[:2]))
            distances.append((obj_name, dist))
        distances.sort(key=lambda item: item[1])
        return distances

    def get_pack_assignment_hint(self, obs: EnvState) -> Dict[str, Any]:
        remaining_items = self.get_remaining_items(obs)
        priority_items = self.get_priority_eligible_items(obs)
        if len(priority_items) == 0:
            priority_items = remaining_items.copy()

        robot_states = {
            agent_name: getattr(obs, self.get_robot_name(agent_name))
            for agent_name in self.get_sim_robots().keys()
        }
        held_items = {
            agent_name: next((c for c in robot_state.contacts if c in self.item_names), None)
            for agent_name, robot_state in robot_states.items()
        }
        holding_agents = [name for name, obj_name in held_items.items() if obj_name is not None]

        if len(holding_agents) > 0:
            actor = holding_agents[0]
            obj_name = held_items[actor]
            preferred_slots = self.get_agent_preferred_empty_slots(obs, actor)
            empty_slots = self.get_empty_slots(obs)
            slot_name = preferred_slots[0] if len(preferred_slots) > 0 else (empty_slots[0] if len(empty_slots) > 0 else None)
            return dict(
                mode="place",
                actor=actor,
                item=obj_name,
                slot=slot_name,
                waiter=("Bob" if actor == "Alice" else "Alice"),
                assignments=[],
            )

        candidate_items = priority_items if len(priority_items) > 0 else remaining_items
        agents = ["Alice", "Bob"]
        if len(candidate_items) == 0:
            return dict(mode="wait", actor=None, item=None, slot=None, waiter=None, assignments=[])

        huge_cost = 1e6
        num_rows = len(agents)
        num_cols = max(len(candidate_items), num_rows)
        cost_matrix = np.full((num_rows, num_cols), huge_cost, dtype=float)
        for row_idx, agent_name in enumerate(agents):
            ranked = dict(self.get_agent_item_distances(obs, agent_name, allowed_items=candidate_items))
            for col_idx, obj_name in enumerate(candidate_items):
                if obj_name not in ranked:
                    continue
                item_dist = ranked[obj_name]
                robot_state = robot_states[agent_name]
                obj_pos = self.physics.data.site(f"{obj_name}_top").xpos.copy()
                vertical_penalty = max(0.0, float(obj_pos[2] - robot_state.ee_xpos[2])) * 0.8
                side_penalty = 0.0
                if agent_name == "Alice" and obj_pos[1] > 0.55:
                    side_penalty += 0.08
                if agent_name == "Bob" and obj_pos[1] < 0.45:
                    side_penalty += 0.08
                cost_matrix[row_idx, col_idx] = item_dist + vertical_penalty + side_penalty

        row_ind, col_ind = linear_sum_assignment(cost_matrix)
        assignments = []
        for row_idx, col_idx in zip(row_ind, col_ind):
            if col_idx >= len(candidate_items):
                continue
            obj_name = candidate_items[col_idx]
            cost = float(cost_matrix[row_idx, col_idx])
            if cost >= huge_cost:
                continue
            assignments.append(
                dict(
                    agent=agents[row_idx],
                    item=obj_name,
                    cost=cost,
                )
            )
        assignments.sort(key=lambda item: item["cost"])
        if len(assignments) == 0:
            return dict(mode="wait", actor=None, item=None, slot=None, waiter=None, assignments=[])

        actor = assignments[0]["agent"]
        obj_name = assignments[0]["item"]
        return dict(
            mode="pick",
            actor=actor,
            item=obj_name,
            slot=None,
            waiter=("Bob" if actor == "Alice" else "Alice"),
            assignments=assignments,
        )

    def format_pack_strategy_hint(self, obs: EnvState) -> str:
        hint = self.get_pack_assignment_hint(obs)
        lines = ["[Strategy Hint]"]
        if hint["mode"] == "place":
            slot_name = hint["slot"] if hint["slot"] is not None else "no_empty_slot"
            lines.append("Hungarian-style assignment summary: finish the in-hand placement first.")
            lines.append(
                f"Recommended current serialized action: {hint['actor']} should PLACE {hint['item']} into {slot_name}; {hint['waiter']} should WAIT."
            )
        elif hint["mode"] == "pick":
            if len(hint["assignments"]) > 0:
                ownership = ", ".join(
                    [f"{item['agent']}->{item['item']}" for item in hint["assignments"]]
                )
                lines.append(
                    f"Hungarian pickup ownership for reachable priority items: {ownership}."
                )
            lines.append(
                f"Recommended current serialized action: {hint['actor']} should PICK {hint['item']}; {hint['waiter']} should WAIT."
            )
        else:
            lines.append("No safe task-progress action found; WAIT unless feedback indicates a better option.")
        return "\n".join(lines) + "\n"

    def describe_robot_state(self, obs, robot_name):
        robot_state = getattr(obs, robot_name)
        x, y, z = robot_state.ee_xpos
        contacts = robot_state.contacts
        contacts = [c for c in contacts if c in self.item_names]
        obj = contacts[0] if len(contacts) > 0 else "nothing"
        agent_name = self.robot_name_map[robot_name]
        reachable_items = self.get_agent_reachable_items(obs, agent_name)
        eligible_items = self.get_priority_eligible_items(obs)
        ranked_items = self.get_agent_item_distances(obs, agent_name, allowed_items=eligible_items)
        reach_desp = ", ".join(reachable_items) if len(reachable_items) > 0 else "none"
        nearest_items = ", ".join([name for name, _ in ranked_items[:2]]) if len(ranked_items) > 0 else "none"
        candidate_label = "nearest opening-pick candidates"
        if len(self.get_remaining_priority_items(obs)) > 0:
            candidate_label = "nearest currently-eligible opening-pick candidates"
        robot_desp = (
            f"{agent_name}'s gripper: ({x:.2f}, {y:.2f}, {z:.2f}), holding {obj}, "
            f"currently reachable unpacked items: {reach_desp}, "
            f"{candidate_label}: {nearest_items}"
        )
        return robot_desp

    def describe_obs(self, obs: EnvState):
        full_desp = "[Scene description]\n"
        table_height = self.physics.data.body("table_top").xpos[2] + 0.15
        full_desp += f"robots must move lower than 0.8 but higher than table height {table_height:.2f}\n"
        remaining_items = self.get_remaining_items(obs)
        remaining_priority_items = self.get_remaining_priority_items(obs)
        occupied_slots = self.get_occupied_slots(obs)
        empty_slots = self.get_empty_slots(obs)
        preferred_slots = self.get_preferred_empty_slots(obs)
        full_desp += f"remaining unpacked items: {', '.join(remaining_items) if len(remaining_items) > 0 else 'none'}\n"
        full_desp += f"must finish before milk/cereal: {', '.join(remaining_priority_items) if len(remaining_priority_items) > 0 else 'none'}\n"
        full_desp += f"empty bin slots: {', '.join(empty_slots) if len(empty_slots) > 0 else 'none'}\n"
        full_desp += f"preferred next slots (outer-first): {', '.join(preferred_slots) if len(preferred_slots) > 0 else 'none'}\n"
        full_desp += self.format_pack_strategy_hint(obs)
        if len(remaining_items) <= 2:
            full_desp += "final packing stage: exactly one robot should act this round and the other should WAIT\n"
        for name in self.item_names:
            full_desp += self.describe_object(obs, name) + "\n"

        for slot_name, slot_xpos in self.bin_slot_xposes.items():
            if slot_name in occupied_slots:
                full_desp += f"{slot_name}: occupied by {occupied_slots[slot_name]}\n"
            else:
                x, y, z = slot_xpos
                full_desp += f"{slot_name}: empty at ({x:.2f}, {y:.2f}, {z:.2f})\n"

        for robot_name, agent_name in self.robot_name_map.items():
            full_desp += self.describe_robot_state(obs, robot_name) + "\n"

        return full_desp

    def describe_task_context(self):
        return PACK_TASK_CONTEXT

    def get_agent_prompt(self, obs, agent_name):
        robot_name = self.get_robot_name(agent_name)
        other_robot = "Alice" if agent_name == "Bob" else "Bob"
        object_desp = "\n".join([self.describe_object(obs, name) for name in self.item_names])

        table_height = self.physics.data.body("table_top").xpos[2] + 0.15
        robot_desp = self.describe_robot_state(obs, robot_name).replace(f"{agent_name}'s", "Your")
        slot_desp = "\n".join(
            [
                f"{slot_name}: ({x:.2f}, {y:.2f}, {z:.2f})" for slot_name, (x, y, z) in self.bin_slot_xposes.items()
            ]
        )

        agent_prompt = f"""
You are {agent_name}, you and robot {other_robot} each stands at a different side of the table, and together you must put all the grocery items into a bin.
Locations of slots in the bin:
{slot_desp}
At current round:
You see the following objects:
{object_desp}
{robot_desp}
Your gripper must move higher than these objects and higher than table height {table_height:.2f}, but move lower than 0.8.
Never forget you are {agent_name}!
Think step-by-step about the task and {other_robot}'s response. Carefully check and correct {other_robot} if they made a mistake.
Discuss with {other_robot} to come up with the best plan and smooth, collision-free paths.
Improve your paths if given [Environment Feedback], choose a different object or target slot if needed.
Think only about the current round. If only two unpacked items remain, exactly one robot should act and the other should WAIT.

When you respond, tell {other_robot} about your status. Respond very concisely but informatively, and do not repeat what others have said.
Propose exactly one action for yourself at the **current** round, select from [Action Options].
End your response by either: 1) output PROCEED, if the plans require further discussion; 2) If everyone has made proposals and got approved, output the final plan, must strictly follow [Action Output Instruction] and [Path Plan Instruction].
"""
        return agent_prompt

    def get_task_feedback(self, llm_plan, pose_dict):
        feedback = ""
        obs = self.get_obs()
        occupied_slots = self.get_occupied_slots(obs)
        chosen_slots = {}
        holding_agents = []
        unpacked_items = self.get_remaining_items(obs)
        remaining_priority_items = self.get_remaining_priority_items(obs)
        preferred_empty_slots = self.get_preferred_empty_slots(obs)
        pick_agents = []
        for agent_name, action_str in llm_plan.action_strs.items():
            if "PICK" not in action_str and "PLACE" not in action_str and "WAIT" not in action_str:
                feedback += f"{agent_name}'s ACTION is invalid, can only PICK, PLACE, or WAIT. "
            robot_state = getattr(obs, self.robot_name_map_inv[agent_name])
            held_objects = [c for c in robot_state.contacts if c in self.item_names]
            if len(held_objects) > 0:
                holding_agents.append(agent_name)
            if "PICK" in action_str:
                if len(held_objects) > 0:
                    feedback += f"{agent_name} is already holding {', '.join(held_objects)}, so it cannot PICK another object. "
                obj_name = action_str.split("PICK")[1].split("PATH")[0].strip()
                if obj_name not in self.item_names:
                    feedback += f"{agent_name} must PICK one of {', '.join(self.item_names)}. "
                elif obj_name not in unpacked_items:
                    feedback += f"{obj_name} is already packed, so {agent_name} must choose an unpacked item. "
                elif obj_name in PACK_LATE_ITEMS and len(remaining_priority_items) > 0:
                    feedback += (
                        f"{agent_name} should not PICK {obj_name} yet because higher-priority items are still unpacked: "
                        f"{', '.join(remaining_priority_items)}. Pack apple, banana, bread, and soda_can before milk/cereal. "
                    )
                else:
                    pick_agents.append((agent_name, obj_name))
            if "PLACE" in action_str:
                place_body = action_str.split("PLACE")[1].split("PATH")[0].strip().split(" ")
                if len(place_body) < 2:
                    feedback += f"{agent_name}'s PLACE action has bad format. "
                else:
                    obj_name = place_body[0]
                    slot_name = " ".join(place_body[1:])
                    if obj_name not in held_objects:
                        held_str = ", ".join(held_objects) if len(held_objects) > 0 else "nothing"
                        feedback += f"{agent_name} cannot PLACE {obj_name} because it is holding {held_str}. "
                    if slot_name not in self.bin_slot_xposes:
                        feedback += f"{slot_name} is not a valid bin slot. "
                    elif agent_name == "Bob" and obj_name == "bread" and "bin_back_right" in preferred_empty_slots and slot_name != "bin_back_right":
                        feedback += (
                            "Bob is holding bread and bin_back_right is still empty. "
                            "Place bread into bin_back_right first before trying any other slot. "
                        )
                    elif slot_name in occupied_slots:
                        feedback += f"{slot_name} is already occupied by {occupied_slots[slot_name]}; choose a different empty slot. "
                    elif slot_name in PACK_INNER_SLOT_ORDER and any(
                        outer_slot in preferred_empty_slots for outer_slot in PACK_OUTER_SLOT_ORDER
                    ):
                        preferred_outer = ", ".join(
                            [slot for slot in PACK_OUTER_SLOT_ORDER if slot in preferred_empty_slots]
                        )
                        feedback += (
                            f"{slot_name} is a middle slot, but outer slots are still empty: {preferred_outer}. "
                            "Place into an outer slot first so later carried objects do not sweep across packed middle obstacles. "
                        )
                    elif slot_name in chosen_slots:
                        feedback += f"{slot_name} is already assigned to {chosen_slots[slot_name]} in this round; choose a different slot. "
                    else:
                        agent_preferred_slots = self.get_agent_preferred_empty_slots(obs, agent_name)
                        if len(agent_preferred_slots) > 0 and slot_name != agent_preferred_slots[0]:
                            preferred_slot = agent_preferred_slots[0]
                            feedback += (
                                f"{agent_name}'s PLACE target {slot_name} is not the safest preferred empty slot from its side. "
                                f"Choose {preferred_slot} first to reduce reach strain and avoid awkward cross-bin placement. "
                            )
                        chosen_slots[slot_name] = agent_name
        empty_slots = self.get_empty_slots(obs)
        place_agents = [agent_name for agent_name, action_str in llm_plan.action_strs.items() if "PLACE" in action_str]
        wait_agents = [agent_name for agent_name, action_str in llm_plan.action_strs.items() if "WAIT" in action_str]
        non_wait_agents = [agent_name for agent_name, action_str in llm_plan.action_strs.items() if "WAIT" not in action_str]
        remaining_unpacked = len(unpacked_items)
        if len(holding_agents) == 1:
            holding_agent = holding_agents[0]
            if holding_agent not in place_agents:
                feedback += (
                    f"Only {holding_agent} is currently holding an object. Finish placing that held object first; "
                    "do not start a new PICK with the other robot in this round. "
                )
            if len(wait_agents) != 1 or len(non_wait_agents) != 1:
                feedback += (
                    "When exactly one robot is holding an object in packing, serialize the round: "
                    "the holding robot should PLACE and the other robot should WAIT. "
                )
        if len(non_wait_agents) != 1:
            feedback += (
                "Packing is fully serialized. Choose exactly one robot to take a non-WAIT action this round, "
                "and make the other robot WAIT. "
            )
        if len(holding_agents) == 0 and len(pick_agents) >= 2:
            eligible_items = self.get_priority_eligible_items(obs)
            for agent_name, obj_name in pick_agents:
                ranked_items = self.get_agent_item_distances(obs, agent_name, allowed_items=eligible_items)
                ranked_names = [name for name, _ in ranked_items]
                if obj_name in ranked_names:
                    rank = ranked_names.index(obj_name)
                    if rank >= 2:
                        nearest_names = ", ".join(ranked_names[:2]) if len(ranked_names) > 1 else ranked_names[0]
                        feedback += (
                            f"{agent_name}'s opening PICK {obj_name} is inefficient and too far for the first round. "
                            f"When both grippers are empty, choose one of the nearest currently-eligible candidates first: {nearest_names}. "
                        )
        if len(holding_agents) >= 2 and len(place_agents) >= 2:
            feedback += (
                "Both robots are already holding objects. In packing, exactly one robot should PLACE this round and the other must WAIT "
                "to avoid arm-object collision and repeated path replanning. "
            )
        if remaining_unpacked <= 2 and len(non_wait_agents) != 1:
            feedback += (
                f"Only {remaining_unpacked} unpacked items remain. "
                "For the final packing stage, exactly one robot may act this round and the other must WAIT to avoid collision. "
            )
        if len(holding_agents) >= 2 and len(place_agents) >= 2 and len(empty_slots) <= 2:
            feedback += (
                "Both robots are already holding objects and only a few slots remain. "
                "Serialize this round: exactly one robot should PLACE while the other WAITs to avoid arm-object collision. "
            )
        return feedback


if __name__ == "__main__":
    import matplotlib.pyplot as plt
    from PIL import Image

    env = PackGroceryTask()
    obs = env.reset()
    print(env.describe_obs(obs))
    print(env.get_agent_prompt(obs, "Alice"))
    print(env.get_agent_prompt(obs, "Bob"))
    breakpoint()
    print(obs.ur5e_robotiq.ee_xquat)
    img = env.physics.render(camera_id="teaser", height=480, width=600)
    im = Image.fromarray(img)
    plt.imshow(img)
    plt.show()
    breakpoint()
