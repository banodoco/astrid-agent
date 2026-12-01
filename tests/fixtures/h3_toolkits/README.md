# CS-9 composed toolkit fixtures

Exactly two new ordinary pack roots live here: `h3_toolkit_story` and
`h3_toolkit_finish`. Both directly require `h3_av` and `h3_nkd_steering`.
The tests install the unchanged, separately pinned NKD source bytes from
`../h3_nkd_package` through the existing release-manifest transaction, then
install these two toolkits through `install_group` from a separate local Git
fixture. Local fixture commits are distinct from the published poms commit.

The toolkits contribute native recipe metadata to `h3_av.provider`; neither
claims a runnable NKD action or external lowering. The story pack also owns a
small versioned data point. The chained test adds a second, distinctly keyed
contribution from the same finish pack and its required direct dependency on
story, then consumes the resolved prompt in the real H3 compiler. This variant
proves an arbitrary ordinary owner chain; it is not an NKD preset interface.

The untouched NKD five-file receipt remains at poms
`601ae1a2ea19079191c410085f6b4fa1af403a9e`, pack-tree-v1
`faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52`.
No point, action or Python source is added to that package. See
`docs/plan67-cs9-proof.md` for completed proof and missing joined inputs.
