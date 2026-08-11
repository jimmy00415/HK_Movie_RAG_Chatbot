"use strict";

const NODE_SHAPES = Object.freeze({
  movie: "round-rectangle",
  person: "ellipse",
  genre: "diamond",
});

function nodeClasses(entity, state, terminalEntityId) {
  const classes = [`node-type-${entity.entity_type}`];
  if (entity.entity_id === state.selectedEntityId) classes.push("is-selected");
  if (entity.entity_id === terminalEntityId) classes.push("is-terminal");
  return classes.join(" ");
}

function edgeClasses(edge, state) {
  const classes = [`predicate-${edge.predicate.toLowerCase().replaceAll("_", "-")}`];
  if (state.path.edgeIds.includes(edge.edge_id)) classes.push("is-committed");
  return classes.join(" ");
}

function stylesheet() {
  return [
    {
      selector: "node",
      style: {
        label: "data(label)",
        color: "#f6f0e5",
        "background-color": "#1b2522",
        "border-color": "#84b89b",
        "border-width": 2,
        shape: "ellipse",
        width: 54,
        height: 54,
        "font-family": "system-ui, sans-serif",
        "font-size": 11,
        "text-wrap": "wrap",
        "text-max-width": 110,
        "text-valign": "bottom",
        "text-margin-y": 9,
      },
    },
    ...Object.entries(NODE_SHAPES).map(([entityType, shape]) => ({
      selector: `.node-type-${entityType}`,
      style: { shape },
    })),
    {
      selector: "node.is-selected",
      style: {
        "background-color": "#ef5b3f",
        "border-color": "#ff795e",
        "border-width": 4,
      },
    },
    {
      selector: "node.is-terminal",
      style: {
        "border-color": "#f6f0e5",
        "border-style": "double",
        "border-width": 5,
      },
    },
    {
      selector: "edge",
      style: {
        label: "data(predicateLabel)",
        width: 2,
        "line-color": "#84b89b",
        "target-arrow-color": "#84b89b",
        "target-arrow-shape": "triangle",
        "curve-style": "bezier",
        color: "#f6f0e5",
        "font-size": 9,
        "text-background-color": "#0d1111",
        "text-background-opacity": 0.85,
        "text-background-padding": 3,
        "text-rotation": "autorotate",
      },
    },
    {
      selector: "edge.is-committed",
      style: {
        width: 4,
        "line-color": "#ff795e",
        "target-arrow-color": "#ff795e",
      },
    },
  ];
}

export function createGraphCanvas({ cytoscapeFactory, container, onInspectEntity }) {
  if (typeof cytoscapeFactory !== "function") {
    throw new TypeError("A Cytoscape factory is required.");
  }
  if (!container) throw new TypeError("A graph canvas container is required.");
  if (typeof onInspectEntity !== "function") {
    throw new TypeError("A graph entity inspection callback is required.");
  }
  const cy = cytoscapeFactory({
    container,
    elements: [],
    style: stylesheet(),
    minZoom: 0.35,
    maxZoom: 2.5,
    wheelSensitivity: 0.16,
    boxSelectionEnabled: false,
  });
  let reducedMotion = false;
  let destroyed = false;
  let renderedNodeIds = new Set();
  let renderedEdgeIds = new Set();

  const nodeActivation = (event) => {
    if (destroyed) return;
    const entityId = event?.target?.data("id");
    if (typeof entityId === "string") onInspectEntity(entityId);
  };
  cy.on("tap", "node", nodeActivation);

  function sameIds(left, right) {
    return left.size === right.size && [...left].every((id) => right.has(id));
  }

  function updateClasses(id, classes) {
    const element = cy.getElementById(id);
    if (element.length > 0) element.classes(classes);
  }

  function render(state) {
    if (destroyed) return;
    const terminal = state.path.entityIds.at(-1) || null;
    const nodes = [...state.nodesById.values()]
      .sort((left, right) => left.entity_id.localeCompare(right.entity_id))
      .map((entity) => ({
        group: "nodes",
        data: {
          id: entity.entity_id,
          label: entity.canonical_label,
          entityType: entity.entity_type,
        },
        classes: nodeClasses(entity, state, terminal),
      }));
    const visibleEdgeIds = new Set(state.path.edgeIds);
    const edges = [...state.edgesById.values()]
      .filter(
        (edge) => state.predicateFilters.has(edge.predicate) || visibleEdgeIds.has(edge.edge_id),
      )
      .sort((left, right) => left.edge_id.localeCompare(right.edge_id))
      .map((edge) => ({
        group: "edges",
        data: {
          id: edge.edge_id,
          source: edge.subject_entity_id,
          target: edge.object_entity_id,
          predicate: edge.predicate,
          predicateLabel: edge.predicate.replaceAll("_", " "),
        },
        classes: edgeClasses(edge, state),
      }));
    const nodeSpecsById = new Map(nodes.map((spec) => [spec.data.id, spec]));
    const edgeSpecsById = new Map(edges.map((spec) => [spec.data.id, spec]));
    const nextNodeIds = new Set(nodeSpecsById.keys());
    const nextEdgeIds = new Set(edgeSpecsById.keys());
    const removedEdgeIds = [...renderedEdgeIds].filter((id) => !nextEdgeIds.has(id));
    const removedNodeIds = [...renderedNodeIds].filter((id) => !nextNodeIds.has(id));
    const addedSpecs = [
      ...nodes.filter((spec) => !renderedNodeIds.has(spec.data.id)),
      ...edges.filter((spec) => !renderedEdgeIds.has(spec.data.id)),
    ];
    const retainedNodeSpecs = nodes.filter((spec) => renderedNodeIds.has(spec.data.id));
    const retainedEdgeSpecs = edges.filter((spec) => renderedEdgeIds.has(spec.data.id));
    const nodeTopologyChanged = !sameIds(renderedNodeIds, nextNodeIds);
    cy.batch(() => {
      for (const edgeId of removedEdgeIds) cy.getElementById(edgeId).remove();
      for (const nodeId of removedNodeIds) cy.getElementById(nodeId).remove();
      if (addedSpecs.length > 0) cy.add(addedSpecs);
      for (const spec of retainedNodeSpecs) updateClasses(spec.data.id, spec.classes);
      for (const spec of retainedEdgeSpecs) updateClasses(spec.data.id, spec.classes);
    });
    renderedNodeIds = nextNodeIds;
    renderedEdgeIds = nextEdgeIds;
    if (nodeTopologyChanged && nextNodeIds.size > 0) {
      cy.layout({
        name: "cose",
        animate: !reducedMotion,
        animationDuration: reducedMotion ? 0 : 240,
        fit: false,
        padding: 32,
        randomize: false,
        nodeRepulsion: 5000,
        idealEdgeLength: 96,
        edgeElasticity: 80,
        nestingFactor: 1.1,
        gravity: 0.28,
        numIter: 400,
        initialTemp: 120,
        coolingFactor: 0.96,
        minTemp: 1,
        maxSimulationTime: 800,
      }).run();
    }
  }

  return Object.freeze({
    render,
    fit() {
      if (!destroyed) cy.fit(undefined, 36);
    },
    reset() {
      if (!destroyed) cy.reset();
    },
    setReducedMotion(value) {
      reducedMotion = value === true;
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      cy.off("tap", "node", nodeActivation);
      cy.destroy();
    },
  });
}
